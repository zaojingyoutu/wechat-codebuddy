#!/usr/bin/env python3
"""微信文本网关。只轮询和回发。WorkBuddy 在 codebuddy_worker.py，停掉本进程不杀它。"""
import fcntl
import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import traceback
import time
import uuid
from pathlib import Path

from weixin_client import (
    ILINK_BASE_URL,
    TYPING_START,
    TYPING_STOP,
    codes,
    get_typing_ticket,
    get_updates,
    is_rate_limited,
    is_session_expired,
    load_context_tokens,
    load_env,
    load_sync_buf,
    media_items,
    message_text,
    ok_response,
    save_context_token,
    save_sync_buf,
    download_inbound_media,
    send_media_file,
    send_text,
    send_typing,
    state_home,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("wechat-pi")

HELP = "\n".join([
    "微信-WorkBuddy 助手",
    "/help 查看说明",
    "/status 查看网关和 WorkBuddy 状态",
    "/model 查看当前模型，/model 模型ID 切换模型",
    "/env 查看网关环境变量，/env 变量名 只看一项",
    "/setenv 变量名 值：设置环境变量（写入 state/.env，重启生效；值不回显、不进对话记录）",
    "/delenv 变量名：删除环境变量（从 state/.env 移除并立即生效）",
    "单独发「查看环境变量」等同于 /env，不交给模型。密钥和 token 只说明已设置，不发值。",
    "/new 停止当前任务并开始新的 WorkBuddy 会话",
    "/stop 停止当前任务，不重做",
    "/killwb 强制杀掉 WorkBuddy 进程（/stop 靠 WorkBuddy 自己响应，WorkBuddy 卡死时失灵；这个直接杀，用于卡死兜底）",
    "其他文字会交给 WorkBuddy。做任务时仍能收新消息，并按顺序排队。",
    "长任务不设时限。还在跑就会继续，做完再发结果，中间不另发进度。",
    "没有做完时会说明原因，不再只回无输出。",
    "单独发「停」等同于 /stop。",
    "单独发「重启」等同于 /new，只新开 WorkBuddy 会话，不交给模型。",
    "单独发「当前模型」查看正在用的模型，不交给模型。",
    "可以直接发图片、视频、文件，我会下载后交给 WorkBuddy 处理。",
    "/send 文件路径：把本机一个文件发给对方，如 /send /sdcard/Download/a.jpg",
    "/wblogin 获取 WorkBuddy 登录链接（点开用微信登录后，后端就是 WorkBuddy）",
    "/wbstatus 查看 WorkBuddy 登录状态",
    "/wxpair 生成微信扫码绑定二维码（发到本微信，用要关联的微信扫）",
    "/wxpairstatus 查微信绑定结果（成功会自动把 token 写进配置）",
])
COMMANDS = ("/help", "/status", "/new", "/stop", "/killwb", "停")
TALK_COMMANDS = {"重启": "new", "当前模型": "model", "查看环境变量": "env", "进度": "status"}


def talk_action(text):
    return TALK_COMMANDS.get(str(text or "").strip(), "")

SECRET_PARTS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "COOKIE", "CREDENTIAL")


def env_command(text):
    stripped = str(text or "").strip()
    return stripped == "/env" or stripped.startswith("/env ")


def secret_env_name(name):
    upper = str(name or "").upper()
    return any(part in upper for part in SECRET_PARTS)


def mask_env_value(name, value):
    text = "" if value is None else str(value)
    if text == "":
        return "未设置"
    if secret_env_name(name):
        return "已设置，长度 %s，值不发到微信" % len(text)
    flat = " ".join(text.split())
    if len(flat) > 120:
        return flat[:120] + "…"
    return flat


def setenv_command(text):
    """识别 /setenv KEY VALUE（值内可含空格）。"""
    stripped = str(text or "").strip()
    if not (stripped == "/setenv" or stripped.startswith("/setenv ")):
        return None
    rest = stripped[len("/setenv"):].strip()
    if not rest:
        return ("", "")
    parts = rest.split(None, 1)
    key = parts[0].strip()
    value = parts[1].strip() if len(parts) > 1 else ""
    return (key, value)


def save_env_var(key, value):
    """把 KEY=VALUE 原子写入 state/.env（保留已有行），返回是否成功。"""
    if not key:
        return False, "变量名为空"
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        return False, "变量名只能含字母/数字/下划线，且不以数字开头"
    path = state_home() / ".env"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    except Exception as exc:  # noqa: BLE001
        return False, "读取失败：%s" % exc
    new_line = "%s=%s" % (key, value)
    replaced = False
    for i, raw in enumerate(lines):
        s = raw.strip()
        if s and not s.startswith("#") and "=" in s and s.split("=", 1)[0].strip() == key:
            lines[i] = new_line
            replaced = True
            break
    if not replaced:
        lines.append(new_line)
    try:
        atomic_write_text(path, "\n".join(lines).rstrip("\n") + "\n")
    except Exception as exc:  # noqa: BLE001
        return False, "写入失败：%s" % exc
    return True, "已更新" if replaced else "已新增"


def delenv_command(text):
    """识别 /delenv KEY。"""
    stripped = str(text or "").strip()
    if not (stripped == "/delenv" or stripped.startswith("/delenv ")):
        return None
    return stripped[len("/delenv"):].strip()


def remove_env_var(key):
    """从 state/.env 删除 KEY（保留其余行），返回 (是否删到, 提示)。"""
    if not key:
        return False, "变量名为空"
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        return False, "变量名只能含字母/数字/下划线，且不以数字开头"
    path = state_home() / ".env"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return False, "state/.env 不存在，没有可删的变量"
    except Exception as exc:  # noqa: BLE001
        return False, "读取失败：%s" % exc
    kept, removed = [], False
    for raw in lines:
        s = raw.strip()
        if (not removed and s and not s.startswith("#") and "=" in s
                and s.split("=", 1)[0].strip() == key):
            removed = True
            continue
        kept.append(raw)
    if not removed:
        return False, "state/.env 里没有 %s 这一项" % key
    try:
        atomic_write_text(path, "\n".join(kept).rstrip("\n") + "\n")
    except Exception as exc:  # noqa: BLE001
        return False, "写入失败：%s" % exc
    return True, "已从 state/.env 删除"


def env_status_text(env, name=""):
    wanted = str(name or "").strip()
    if wanted:
        if wanted in env:
            return "%s=%s" % (wanted, mask_env_value(wanted, env.get(wanted)))
        if wanted in os.environ:
            return "%s=%s（进程环境）" % (wanted, mask_env_value(wanted, os.environ.get(wanted)))
        return "没有这个变量：%s" % wanted
    lines = ["网关 state/.env："]
    for key in sorted(env):
        lines.append("%s=%s" % (key, mask_env_value(key, env.get(key))))
    wpi = sorted(key for key in os.environ if key.startswith("WPI_"))
    if wpi:
        lines.append("进程里的 WPI_：")
        for key in wpi:
            lines.append("%s=%s" % (key, mask_env_value(key, os.environ.get(key))))
    return "\n".join(lines)



EXIT_REASON = {"reason": "进程异常退出"}
SEND_LOCK = threading.Lock()


def truthy(value):
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def clip(text, limit=20):
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat or "这条消息"
    return flat[:limit] + "…"


def as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def slow_after_s():
    raw = os.environ.get("WPI_SLOW_AFTER_S", "").strip()
    if not raw:
        return 240.0
    try:
        return float(raw)
    except ValueError:
        return 240.0


def atomic_write_text(path, text):
    """原子写纯文本（不 JSON 序列化）。用于 .env 这类 KEY=VALUE 文件。
    修复：之前 save_env_var 误用 atomic_write（内部 json.dumps），把换行变成字面 \n、整体加引号，写坏 .env。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("%s.%s.tmp" % (path.name, os.getpid()))
    tmp.write_text(text, encoding="utf-8")
    try:
        os.chmod(str(tmp), 0o600)
    except OSError:
        pass
    os.replace(str(tmp), str(path))


def atomic_write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("%s.%s.tmp" % (path.name, os.getpid()))
    tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    try:
        os.chmod(str(tmp), 0o600)
    except OSError:
        pass
    os.replace(str(tmp), str(path))


def _hold_gateway_lock():
    """网关单例守卫。同一时刻只允许一个 main.py 跑 outbox，
    防止两个进程同时读到同一条 pending 各发一次（消息重复）。
    拿不到锁说明已有实例在跑，返回 None 让本次启动退出。"""
    path = state_home() / "gateway.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        log.info("gateway already running, exit this duplicate")
        return None
    return fd


def read_json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


class JobLock(object):
    def __enter__(self):
        path = state_home() / "pending.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)
        return False


def pending_dir():
    path = state_home() / "pending"
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(state_home()), 0o700)
        os.chmod(str(path), 0o700)
    except OSError:
        pass
    return path


def pairing_users():
    path = state_home() / "pairing" / "weixin-approved.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(data, dict):
        return set()
    return {str(key).strip() for key in data if str(key).strip()}


def allowed(env, user_id):
    if truthy(env.get("WEIXIN_ALLOW_ALL_USERS")):
        return True
    raw = str(env.get("WEIXIN_ALLOWED_USERS") or "").replace(";", ",")
    names = {item.strip() for item in raw.split(",") if item.strip()}
    names.update(pairing_users())
    home = str(env.get("WEIXIN_HOME_CHANNEL") or "").strip()
    if home:
        names.add(home)
    return user_id in names


def _load_jobs_unlocked():
    jobs = []
    for path in sorted(pending_dir().glob("*.json")):
        data = read_json(path)
        if data and data.get("user_id") and data.get("text") and data.get("id"):
            jobs.append(data)
    jobs.sort(key=lambda item: item.get("created_at") or 0)
    return jobs


def load_jobs():
    with JobLock():
        return _load_jobs_unlocked()


def save_job(job):
    with JobLock():
        atomic_write(pending_dir() / ("%s.json" % job["id"]), job)


def update_job(job_id, fn):
    with JobLock():
        path = pending_dir() / ("%s.json" % job_id)
        job = read_json(path)
        if not job:
            return None
        fn(job)
        atomic_write(path, job)
        return job


def _done_keys_unlocked():
    data = read_json(state_home() / "done-keys.json") or {}
    return [item for item in data.get("keys") or [] if isinstance(item, str)]


def _remember_done_unlocked(key):
    if not key:
        return
    keys = [item for item in _done_keys_unlocked() if item != key]
    keys.append(key)
    atomic_write(state_home() / "done-keys.json", {"keys": keys[-200:]})


def already_done(key):
    if not key:
        return False
    with JobLock():
        return key in _done_keys_unlocked()


def remember_done(key):
    with JobLock():
        _remember_done_unlocked(key)


def delete_job(job):
    with JobLock():
        path = pending_dir() / ("%s.json" % job["id"])
        try:
            path.unlink()
        except OSError:
            pass
        _remember_done_unlocked(job.get("key") or "")


def find_job(key):
    for job in load_jobs():
        if job.get("key") == key:
            return job
    return None


def media_dir(user_id):
    path = state_home() / "media" / (user_id or "unknown")
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(path), 0o700)
    except OSError:
        pass
    return path


def describe_media(descs, img_descs=None):
    """拼媒体说明。图片若已识别（img_descs: {path: 描述}），把文字描述一起给出。"""
    img_descs = img_descs or {}
    lines = []
    for d in descs:
        label = d.get("label") or "媒体"
        path = d.get("path") or ""
        desc = img_descs.get(path)
        if desc:
            lines.append("[收到%s：%s]\n图片内容：\n%s" % (label, path, desc))
        else:
            lines.append("[收到%s：%s]" % (label, path))
    return "\n".join(lines)


def download_media_for_message(env, message, user_id):
    """下载这条消息里的所有媒体到本用户目录，返回描述列表 [{label, path, ...}]。"""
    descs = media_items(message)
    if not descs:
        return []
    dest = media_dir(user_id)
    try:
        saved = download_inbound_media(message, str(dest))
    except Exception as exc:
        log.error("inbound media download failed: %s", type(exc).__name__)
        return []
    out = []
    for d, (label, path) in zip(descs, saved):
        entry = dict(d)
        entry["path"] = str(path)
        out.append(entry)
        log.info("inbound media %s -> %s", label, path)
    return out


# 图片识别可选功能：如需启用，自行实现 recognize_image_media(descs) -> {path: 描述}
# 依赖外部 image-vision skill + API key，分发版不内置

def recognize_image_media(descs):
    """占位：返回空映射。要启用图片识别，替换为真实实现。"""
    return {}


def extract_media_markers(text):
    """从 WorkBuddy 回复里取出 [send-media] /path 行，返回 (正文, [路径])。"""
    keep = []
    paths = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("[send-media]"):
            p = stripped[len("[send-media]"):].strip().strip('"')
            if p:
                paths.append(p)
            continue
        keep.append(line)
    return "\n".join(keep).strip(), paths


def message_key(message, text):
    # 稳定 id 优先：真实入站消息的 id 在 item_list[].msg_id（顶层 message_id 通常没有）。
    # 重复投递时 msg_id 稳定，用它去重才能拦住同一条消息被处理两次。
    message_id = str(message.get("message_id") or "").strip()
    if not message_id:
        for _item in message.get("item_list") or []:
            _mid = str(_item.get("msg_id") or "").strip()
            if _mid:
                message_id = _mid
                break
    if message_id:
        return "id:" + message_id
    # 兜底：没有稳定 id 时才用 user+context_token+text 指纹。
    # 注意：context_token 每条会变，重复投递时指纹不同——这只是最后手段，不应依赖。
    user_id = str(message.get("from_user_id") or "").strip()
    token = str(message.get("context_token") or "").strip()
    digest = hashlib.sha256(("%s\n%s\n%s" % (user_id, token, text)).encode("utf-8")).hexdigest()[:24]
    return "fp:" + digest


def write_control(op):
    with JobLock():
        atomic_write(state_home() / "control.json", {"op": op, "at": time.time()})


def model_settings_path():
    return state_home() / "model.json"


def enabled_model_ids():
    """CodeBuddy(WorkBuddy) 支持的模型 ID 列表，用于 /model 校验。"""
    return [
        "hy4flash-free", "hy4std", "hy4flash",
        "deepseek-v4.1-flash", "deepseek-v4-pro",
        "glm-5.4", "glm-5.3", "glm-5.3-flash", "glm-5.2",
        "kimi-k3.1-pro", "kimi-k3-1", "kimi-k2.8-preview",
        "minimax-m4", "minimax-m3.1-flash",
        "step-5", "mimo-v2.6-pro", "space-bunny",
    ]


def read_model_setting():
    data = read_json(model_settings_path()) or {}
    return str(data.get("model") or "").strip()


def write_model_setting(model):
    with JobLock():
        atomic_write(model_settings_path(), {"model": model, "at": time.time()})


def model_status_text():
    current = read_model_setting()
    if current:
        source = "已用 /model 设过"
    else:
        current = os.environ.get("WPI_PI_MODEL", "").strip()
        source = "来自 .env"
    if not current:
        return "当前模型：WorkBuddy 默认（未单独设置）。\n用「/model 模型ID」切换，例如「/model deepseek-v4.1-flash」。"
    return "当前模型：%s（%s）\n可用模型：\n%s" % (
        current, source, "\n".join("- " + name for name in enabled_model_ids()) or "（读不到可选列表）")


def take_control():
    with JobLock():
        path = state_home() / "control.json"
        data = read_json(path)
        if not data:
            return ""
        try:
            path.unlink()
        except OSError:
            pass
        return str(data.get("op") or "")


REF_STORE_PATH = Path(__file__).resolve().parent / "state" / "ref-msg-store.json"
REF_STORE_CAP = 800


def store_ref_save(message):
    """把入站消息的 msg_id → 文本 存进映射表，供后续引用反查。"""
    try:
        store = {}
        if REF_STORE_PATH.exists():
            store = json.loads(REF_STORE_PATH.read_text(encoding="utf-8")) or {}
    except Exception:
        store = {}
    added = 0
    for item in message.get("item_list") or []:
        mid = str(item.get("msg_id") or "").strip()
        if not mid:
            continue
        t = str(((item.get("text_item") or {}).get("text") or "")).strip()
        if not t:
            continue
        store[mid] = {"t": t, "ts": time.time()}
        added += 1
    if added:
        try:
            if len(store) > REF_STORE_CAP:
                keep = sorted(store.items(), key=lambda kv: kv[1].get("ts", 0))[-REF_STORE_CAP:]
                store = dict(keep)
            atomic_write(REF_STORE_PATH, store)
        except Exception as exc:
            log.error("ref-store save failed: %s", type(exc).__name__)
    return added


def store_ref_save_id(mid, text):
    """存单条 msg_id → 文本（用于 outbound 机器人回复，响应里的 message_id）。"""
    mid = str(mid or "").strip()
    text = str(text or "").strip()
    if not mid or not text:
        return
    try:
        store = {}
        if REF_STORE_PATH.exists():
            store = json.loads(REF_STORE_PATH.read_text(encoding="utf-8")) or {}
    except Exception:
        store = {}
    store[mid] = {"t": text, "ts": time.time()}
    try:
        if len(store) > REF_STORE_CAP:
            keep = sorted(store.items(), key=lambda kv: kv[1].get("ts", 0))[-REF_STORE_CAP:]
            store = dict(keep)
        atomic_write(REF_STORE_PATH, store)
    except Exception as exc:
        log.error("ref-store save-id failed: %s", type(exc).__name__)


def store_ref_lookup(message):
    """引用消息：用 ref_msg.message_item.msg_id 反查被引用原文；查到则拼进文本。"""
    appended = False
    for item in message.get("item_list") or []:
        ref = (item.get("ref_msg") or {}).get("message_item") or {}
        ref_id = str(ref.get("msg_id") or "").strip()
        if not ref_id:
            continue
        quoted = ""
        try:
            if REF_STORE_PATH.exists():
                store = json.loads(REF_STORE_PATH.read_text(encoding="utf-8")) or {}
                quoted = str((store.get(ref_id) or {}).get("t") or "").strip()
        except Exception:
            quoted = ""
        if quoted:
            item.setdefault("text_item", {})["text"] = (
                "[引用] " + quoted + "\n" + str((item.get("text_item") or {}).get("text") or "")
            ).strip()
            appended = True
        else:
            log.info("ref-store miss msg_id=%s", ref_id)
    return appended


def ingest(env, message):
    user_id = str(message.get("from_user_id") or "").strip()
    if not user_id or not allowed(env, user_id):
        log.info("skip message, sender not paired")
        return None
    if user_id == str(env.get("WEIXIN_ACCOUNT_ID") or "").strip():
        log.info("skip message, from self")
        return None
    text = message_text(message)
    store_ref_lookup(message)
    store_ref_save(message)
    context = str(message.get("context_token") or "").strip()
    stripped = text.strip()
    is_command = (stripped == "继续" or stripped in COMMANDS or talk_action(stripped)
                  or stripped == "/model"
                  or stripped.startswith("/model ") or stripped.startswith("/send ")
                  or env_command(stripped) or setenv_command(stripped) is not None)
    if not is_command:
        descs = download_media_for_message(env, message, user_id)
        if descs:
            # 收到媒体：图片先自动识别成文字，再连同路径一起拼进交给 WorkBuddy 的文本。
            img_descs = recognize_image_media(descs)
            if img_descs:
                log.info("vision recognized images=%s", len(img_descs))
            shown = describe_media(descs, img_descs)
            text = (text + "\n" + shown).strip() if text else shown
            log.info("inbound media items=%s", len(descs))
    if not text:
        return None
    stripped = text.strip()
    if stripped == "继续" and running_job():
        log.info("command 继续")
        return {"kind": "command", "user_id": user_id, "text": stripped, "context_token": context}
    if stripped in COMMANDS or talk_action(stripped):
        log.info("command %s", stripped)
        return {"kind": "command", "user_id": user_id, "text": stripped, "context_token": context}
    if stripped == "/model" or stripped.startswith("/model "):
        log.info("command /model")
        return {"kind": "command", "user_id": user_id, "text": stripped, "context_token": context}
    if env_command(stripped):
        log.info("command /env")
        return {"kind": "command", "user_id": user_id, "text": stripped, "context_token": context}
    if setenv_command(stripped) is not None:
        log.info("command /setenv")
        return {"kind": "command", "user_id": user_id, "text": stripped, "context_token": context}
    key = message_key(message, text)
    if already_done(key):
        log.info("skip finished message")
        return None
    existing = find_job(key)
    if existing:
        log.info("pending already queued")
        return {"kind": "job", "job": existing, "user_id": user_id, "context_token": context}
    job = {
        "id": uuid.uuid4().hex,
        "key": key,
        "user_id": user_id,
        "text": text,
        "context_token": context,
        "created_at": time.time(),
        "attempts": 0,
        "last_partial": "",
        "retry_notice": "",
        "retry_notice_sent": False,
        "phase": "run",
        "ready_reply": "",
        "resume": False,
    }
    save_job(job)
    log.info("queued chars=%s", len(text))
    return {"kind": "job", "job": job, "user_id": user_id, "context_token": context}


class TypingHint(object):
    # 回复期间让微信顶部名称处显示正在输入。大约 5 秒会灭，所以每 2 秒续一次。

    def __init__(self, base, token, user_id, context_token):
        self.base = base
        self.token = token
        self.user_id = user_id
        self.context_token = context_token
        self.ticket = ""
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="wechat-typing")
        self.thread.daemon = True

    def start(self):
        self.thread.start()

    def close(self):
        self.stop.set()
        self.thread.join(3)

    def _ticket(self):
        if self.ticket:
            return self.ticket
        ticket, resp = get_typing_ticket(self.base, self.token, self.user_id, self.context_token)
        if not ticket or not ok_response(resp):
            ret, errcode = codes(resp)
            log.warning("typing ticket missing ret=%s errcode=%s", ret, errcode)
            return ""
        self.ticket = ticket
        return ticket

    def _push(self, status):
        ticket = self._ticket()
        if not ticket:
            return
        resp = send_typing(self.base, self.token, self.user_id, ticket, status)
        if not ok_response(resp):
            ret, errcode = codes(resp)
            log.warning("typing status=%s ret=%s errcode=%s", status, ret, errcode)
            if status == TYPING_START:
                self.ticket = ""

    def _run(self):
        while not self.stop.is_set():
            try:
                self._push(TYPING_START)
            except Exception as exc:
                log.warning("typing failed: %s", type(exc).__name__)
            if self.stop.wait(2):
                break
        try:
            if self.ticket:
                self._push(TYPING_STOP)
        except Exception as exc:
            log.warning("typing stop failed: %s", type(exc).__name__)


def deliver_media(env, user_id, path, context_token):
    """把一个本地文件作为图片/视频/文件发出去。返回是否成功。"""
    if not user_id or not path:
        return False
    base = (env.get("WEIXIN_BASE_URL") or ILINK_BASE_URL).rstrip("/")
    with SEND_LOCK:
        try:
            result, media_type, name = send_media_file(
                base, env["WEIXIN_TOKEN"], user_id, path, context_token or None)
        except Exception as exc:
            log.error("send media failed: %s", type(exc).__name__)
            return False
    ret, errcode = codes(result)
    log.info("outbound media ret=%s errcode=%s type=%s name=%s", ret, errcode, media_type, name)
    return ok_response(result)


def deliver_with_media(env, user_id, text, context_token):
    """先发文字正文，再发正文里 [send-media] 标记的文件。全部成功才算成功。"""
    body, paths = extract_media_markers(text)
    ok = True
    if body:
        ok = deliver(env, user_id, body, context_token)
    for p in paths:
        if not deliver_media(env, user_id, p, context_token):
            ok = False
            deliver(env, user_id, "文件发不出去：%s" % p, context_token)
    if not body and not paths:
        ok = deliver(env, user_id, (text or "").strip(), context_token)
    return ok


_RECENT_SENT = {}  # 指纹 -> 上次发送时间，用于短期内拦截重复投递


def deliver(env, user_id, text, context_token):
    if not text or not user_id:
        return False
    base = (env.get("WEIXIN_BASE_URL") or ILINK_BASE_URL).rstrip("/")
    with SEND_LOCK:
        # 去重：相同 user+内容 在短窗口内只发一次，拦截上游重复投递（微信端会出现重复消息）
        import time as _time
        now = _time.time()
        fp = hashlib.md5((str(user_id) + "\n" + text).encode("utf-8", "ignore")).hexdigest()
        _tb = traceback.extract_stack(limit=4)
        _caller = "%s:%s" % (_tb[-2].name, _tb[-2].lineno) if len(_tb) >= 2 else "?"
        log.info("deliver fp=%s thread=%s caller=%s chars=%s ctx=%s", fp[:8], threading.current_thread().name, _caller, len(text), bool(context_token))
        last_t = _RECENT_SENT.get(fp, 0)
        if now - last_t < 8:
            log.info("skip duplicate outbound within %ds chars=%s", 8, len(text))
            return True
        # 关键：先记指纹再发送，避免并发时第二次检查发生在第一次记录前而漏拦
        _RECENT_SENT[fp] = now
        # 清理过期指纹，避免字典无限增长
        if len(_RECENT_SENT) > 256:
            cutoff = now - 64
            for _k in [k for k, t in _RECENT_SENT.items() if t < cutoff]:
                _RECENT_SENT.pop(_k, None)
        try:
            result = send_text(base, env["WEIXIN_TOKEN"], user_id, text, context_token or None)
            _r, _e = codes(result)
            log.info("send#1 ret=%s errcode=%s", _r, _e)
            if not ok_response(result) and context_token:
                log.info("fallback send#2 (ctx=None) after #1 ret=%s", _r)
                result = send_text(base, env["WEIXIN_TOKEN"], user_id, text, None)
        except Exception as exc:
            log.error("send failed: %s", type(exc).__name__)
            return False
    ret, errcode = codes(result)
    log.info("outbound ret=%s errcode=%s chars=%s", ret, errcode, len(text))
    # 把机器人回复的 message_id → 文本 也存进映射表（供引用机器人回复时反查）
    try:
        mid = str((result or {}).get("message_id") or "").strip()
        if mid and text.strip():
            store_ref_save_id(mid, text.strip())
    except Exception:
        pass
    if is_session_expired(result):
        log.error("send session not ready ret=%s errcode=%s", ret, errcode)
    return ok_response(result)


def job_context(job, tokens):
    user_id = str(job.get("user_id") or "")
    return str(job.get("context_token") or "") or tokens.get(user_id) or ""


def final_text(text, reply, recovered):
    if not recovered:
        return reply
    if str(reply).startswith("这条任务连续"):
        return "网关已恢复，但这条任务没有做完：%s\n\n%s" % (clip(text), reply)
    return "未完成的任务已做完：%s\n\n%s" % (clip(text), reply)


def situation_text(partial):
    lines = [line.strip() for line in str(partial or "").replace("\r", "").split("\n") if line.strip()]
    body = "\n".join(lines)
    if not body:
        return "还没有形成可发送的正文，原来的 WorkBuddy 仍在做。"
    if len(body) > 800:
        return "前面已省略。\n" + body[-800:]
    return body


def summary_text(job):
    lines = []
    if job.get("situation_same"):
        lines.append("进展和上次相同。")
    try:
        stalls = int(job.get("stall_count") or 0)
    except (TypeError, ValueError):
        stalls = 0
    if stalls >= 3 and stalls % 3 == 0:
        lines.append("疑似卡住。回复「停」会结束这一条，不会重做。")
    lines.extend(["当前情况：", situation_text(job.get("last_partial"))])
    return "\n".join(lines)


def running_job():
    for job in load_jobs():
        if job.get("phase") == "run" and job.get("started_at") and not job.get("suppress_reply"):
            return job
    return None


def visible_jobs():
    rows = []
    for job in load_jobs():
        if job.get("suppress_reply") or job.get("phase") == "dropped":
            continue
        rows.append(job)
    return rows


def suppress_running():
    dropped = False
    for job in load_jobs():
        if job.get("phase") == "run" and job.get("started_at") and not job.get("suppress_reply"):
            def edit(item):
                item["phase"] = "dropped"
                item["suppress_reply"] = True
                item["ready_reply"] = ""
            update_job(job["id"], edit)
            dropped = True
    return dropped


def pid_alive(pid):
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _cmdline(pid):
    try:
        raw = open("/proc/%s/cmdline" % pid, "rb").read()
    except OSError:
        return ""
    return raw.replace(b"\0", b" ").decode("utf-8", "replace")


def worker_alive():
    info = read_json(state_home() / "worker.json") or {}
    pid = as_int(info.get("pid"))
    if not pid_alive(pid):
        return False
    return "codebuddy_worker.py" in _cmdline(pid)


def ensure_worker():
    if worker_alive():
        return as_int((read_json(state_home() / "worker.json") or {}).get("pid"))
    root = Path(__file__).resolve().parent
    log_path = root / "worker.log"
    handle = open(str(log_path), "ab", buffering=0)
    worker_env = os.environ.copy()
    try:
        for _ek, _ev in load_env().items():
            if _ek and _ev and _ek not in worker_env:
                worker_env[_ek] = str(_ev)
    except Exception:
        pass
    subprocess.Popen(
        [sys.executable, "-u", str(root / "codebuddy_worker.py")],
        cwd=str(root),
        stdin=subprocess.DEVNULL,
        stdout=handle,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        env=worker_env,
    )
    handle.close()
    deadline = time.time() + 3
    while time.time() < deadline:
        if worker_alive():
            pid = as_int((read_json(state_home() / "worker.json") or {}).get("pid"))
            log.info("worker ready pid=%s", pid)
            return pid
        time.sleep(0.1)
    log.warning("worker did not publish pid")
    return 0


def _elapsed_text(started_at):
    """把 started_at 转成「X 分 Y 秒 / X 小时 Y 分」这类易读时长。"""
    try:
        secs = int(time.time() - float(started_at))
    except (TypeError, ValueError):
        return ""
    if secs < 0:
        secs = 0
    if secs < 60:
        return "%d 秒" % secs
    if secs < 3600:
        return "%d 分 %d 秒" % (secs // 60, secs % 60)
    return "%d 小时 %d 分" % (secs // 3600, (secs % 3600) // 60)


def progress_text(job):
    """把一条 run 中的 job 拼成主动查询用的进度文本。
    复用 situation_text()（取 last_partial），另加已运行时长和卡住提醒。
    数据全来自 job 文件（worker 每 0.4 秒更新），网关不碰 pi 进程。"""
    lines = ["任务「%s」" % clip(job.get("text"), 24)]
    elapsed = _elapsed_text(job.get("started_at"))
    if elapsed:
        lines.append("已运行 %s。" % elapsed)
    partial = str(job.get("last_partial") or "")
    activity = str(job.get("activity") or "").strip()
    # 优先显示“正在执行什么”（工具名+命令）：即使 pi 没吐正文（如纯 SSH 重连），
    # 也能让用户看到它在干嘛，而不是笼统的"仍在做"。
    if activity:
        lines.append("正在做：")
        lines.append(situation_text(activity))
    elif partial.strip():
        lines.append("当前：")
        lines.append(situation_text(partial))
    else:
        lines.append("WorkBuddy 还没产出可见内容，仍在做。")
    try:
        stalls = int(job.get("stall_count") or 0)
    except (TypeError, ValueError):
        stalls = 0
    # 卡死判断：结合运行时长 + 有无进展，给出明确信号和下一步建议。
    # activity（正在执行的工具）在变 = 在干活；长时间不变 + stall 累加 = 疑似卡死。
    if stalls >= 3:
        lines.append("")
        lines.append("⚠️ 疑似卡住：连续 %s 次没新进展。" % stalls)
        lines.append("· 长任务只要还在动就会一直跑，不设时限。")
        lines.append("· 确认卡死：回复「停」结束这一条（不重做）；WorkBuddy 本身卡死（「停」也没反应）发 /killwb 强杀。")
    elif stalls > 0:
        lines.append("（%s 次没新进展，可能在外部服务重试，继续观察）" % stalls)
    return "\n".join(lines)


def killwb_text():
    """强制杀掉 WorkBuddy 进程（不走 worker 的 control 轮询）。
    用途：worker 活着但 pi 卡死、或 /stop 靠 pi 自己响应失灵时的兕底。
    杀掉后 worker 会检测到 pi 退出，按现有逻辑重试或汇报，不会卡死整个 worker。"""
    info = read_json(state_home() / "worker.json") or {}
    worker_pid = as_int(info.get("worker_pid"))
    if not worker_pid or not pid_alive(worker_pid):
        return "WorkBuddy 现在没有在跑的进程，不需要杀。"
    try:
        # 杀整个进程组：pi 下面可能挂着 mcp server 等子进程，一并清掉。
        os.killpg(os.getpgid(worker_pid), signal.SIGKILL)
    except ProcessLookupError:
        return "WorkBuddy 进程刚好退出了，不需要杀。"
    except PermissionError:
        return "杀 WorkBuddy 失败：没有权限（pid=%s）。" % worker_pid
    except Exception as exc:
        return "杀 WorkBuddy 失败：%s（pid=%s）。" % (type(exc).__name__, worker_pid)
    return "已强制杀掉 WorkBuddy 进程（pid=%s）。正在做的这条会按重试/汇报处理；如果还卡，可再发 /killwb 或 /new。" % worker_pid


def status_text():
    alive = worker_alive()
    info = read_json(state_home() / "worker.json") or {}
    worker_pid = as_int(info.get("worker_pid"))
    if alive:
        pi_state = "在运行" if (worker_pid and pid_alive(worker_pid)) else "还没有会话"
    else:
        pi_state = "未启动"
    # 有任务在跑时，主动查询返回实时进度（数据来自 job 文件，worker 0.4 秒刷一次）。
    job = running_job()
    if job is not None:
        return progress_text(job)
    jobs = visible_jobs()
    if not jobs:
        return "网关在运行。WorkBuddy %s。没有未完成的任务。" % pi_state
    return "网关在运行。WorkBuddy %s。未完成 %s 条，最前面是「%s」。" % (
        pi_state, len(jobs), clip(jobs[0].get("text")))


def handle_command(env, tokens, item):
    user_id = item["user_id"]
    context = item.get("context_token") or tokens.get(user_id) or ""
    text = item["text"]
    if text == "/help":
        deliver(env, user_id, HELP, context)
        return
    if text == "/send" or text.startswith("/send "):
        arg = text[len("/send"):].strip()
        if not arg:
            deliver(env, user_id, "用法：/send 文件路径", context)
            return
        p = os.path.expanduser(arg)
        if not os.path.isfile(p):
            deliver(env, user_id, "找不到文件：%s" % arg, context)
            return
        if deliver_media(env, user_id, p, context):
            deliver(env, user_id, "已发送：%s" % os.path.basename(p), context)
        else:
            deliver(env, user_id, "文件发不出去：%s" % arg, context)
        return
    if text == "/killwb":
        deliver(env, user_id, killwb_text(), context)
        return
    if text == "/status" or talk_action(text) == "status":
        deliver(env, user_id, status_text(), context)
        return
    if env_command(text) or talk_action(text) == "env":
        arg = text[len("/env"):].strip() if env_command(text) else ""
        deliver(env, user_id, env_status_text(env, arg), context)
        return
    se = setenv_command(text)
    if se is not None:
        key, value = se
        if not key:
            deliver(env, user_id,
                    "用法：/setenv 变量名 值\n例：/setenv OPENROUTER_API_KEY sk-or-v1-xxxx\n（值不回显、不进对话记录，写入 state/.env，重启后仍生效）",
                    context)
            return
        ok, msg = save_env_var(key, value)
        if ok:
            # 立即注入当前进程环境: pi worker 拉起时用 os.environ.copy(),
            # 不用重启网关,新拉起的 pi 就能直接读到新变量。
            os.environ[key] = value
            env[key] = value  # 同步缓存,让 /env 立即看到
            masked = mask_env_value(key, value)
            deliver(env, user_id, "✅ %s（%s）。值不回显：当前=%s" % (key, msg, masked), context)
        else:
            deliver(env, user_id, "❌ 设置失败：%s" % msg, context)
        return
    de = delenv_command(text)
    if de is not None:
        key = de
        if not key:
            deliver(env, user_id,
                    "用法：/delenv 变量名\n例：/delenv OPENROUTER_API_KEY\n（从 state/.env 删除并立即从当前进程移除，无需重启）",
                    context)
            return
        if key in ("WEIXIN_TOKEN", "WEIXIN_ACCOUNT_ID"):
            deliver(env, user_id,
                    "⚠️ %s 是网关启动必需项，不允许删除。" % key, context)
            return
        ok, msg = remove_env_var(key)
        if ok:
            # 立即从当前进程环境和网关缓存移除，下条消息拉起的 pi 就读不到了。
            os.environ.pop(key, None)
            env.pop(key, None)
            deliver(env, user_id, "✅ %s（%s）。当前进程已移除，无需重启。" % (key, msg), context)
        else:
            deliver(env, user_id, "❌ 删除失败：%s" % msg, context)
        return
    if text == "/model" or text.startswith("/model "):
        arg = text[len("/model"):].strip()
        if not arg:
            deliver(env, user_id, model_status_text(), context)
            return
        arg = arg.split()[0]
        allowed = enabled_model_ids()
        if allowed and arg not in allowed:
            reply = "不认识模型「%s」。可用模型：\n%s\n当前仍是：%s" % (
                arg,
                "\n".join("- " + name for name in allowed),
                read_model_setting() or os.environ.get("WPI_PI_MODEL") or "pi 默认")
            deliver(env, user_id, reply, context)
            return
        previous = read_model_setting() or os.environ.get("WPI_PI_MODEL", "").strip()
        write_model_setting(arg)
        dropped = suppress_running()
        if previous == arg and not dropped:
            reply = "模型本来就是「%s」，没有变化。" % arg
        elif dropped:
            reply = "已切换到模型「%s」，并停止了正在做的任务。这条不会重做。" % arg
        else:
            reply = "已切换到模型「%s」，WorkBuddy 会用新模型重新开始。" % arg
        write_control("model")
        deliver(env, user_id, reply, context)
        return
    if text == "继续":
        if running_job():
            reply = "还在做，不会停。做完再发完整结果。"
        else:
            reply = "当前没有正在做的任务。"
        deliver(env, user_id, reply, context)
        return
    if talk_action(text) == "model":
        deliver(env, user_id, model_status_text(), context)
        return
    if talk_action(text) == "new":
        text = "/new"
    dropped = suppress_running()
    if text == "/new":
        write_control("new")
        if dropped:
            reply = "已停止正在做的任务，并开始新的 WorkBuddy 会话。被停掉的那条不会重做。"
        else:
            reply = "已开始新的 WorkBuddy 会话。"
    else:
        write_control("stop")
        if dropped:
            reply = "已停止正在做的任务。这条不会重做，已排队的还会继续。"
        else:
            reply = "当前没有正在做的任务。"
    deliver(env, user_id, reply, context)


def _send_ready(env, tokens, job, outbox=None):
    packed = {}

    def edit(item):
        if item.get("suppress_reply") or item.get("phase") != "reply":
            return
        reply = str(item.get("ready_reply") or "")
        if not reply:
            return
        if not item.get("wrapped") and item.get("resume"):
            reply = final_text(item.get("text") or "", reply, True)
            item["ready_reply"] = reply
        item["wrapped"] = True
        # 幂等 key：发送前就落到 job 上并持久化，用于崩溃恢复时判定这条是否已发过。
        if not item.get("send_key"):
            item["send_key"] = item.get("key") or ("sent:" + str(item.get("id")))
        packed["job"] = dict(item)
        packed["text"] = reply

    update_job(job["id"], edit)
    if not packed:
        return
    saved = packed["job"]
    send_key = str(saved.get("send_key") or "")
    # 崩溃恢复：若上次已发出去但还没来得及 delete_job，这里按幂等 key 拦住，不重发。
    if send_key and already_done(send_key):
        log.info("send_ready skip already-sent key=%s id=%s", send_key[:16], saved.get("id"))
        delete_job(saved)
        return
    if deliver_with_media(env, saved.get("user_id"), packed["text"], job_context(saved, tokens)):
        # 先记幂等 key 再删 job：若记完 key、删 job 前崩溃，重启会走上面的 skip 分支。
        if send_key:
            remember_done(send_key)
        delete_job(saved)
        try:
            if outbox is not None:
                outbox._stop_hint()
        except Exception:
            pass


def process_outbox_once(env, tokens, outbox=None):
    active = None
    for job in load_jobs():
        if job.get("phase") == "dropped" or job.get("suppress_reply"):
            delete_job(job)
            continue
        if job.get("crash_notice") and not job.get("crash_notice_sent"):
            if deliver(env, job.get("user_id"), job.get("crash_notice"), job_context(job, tokens)):
                def mark_crash(item):
                    item["crash_notice_sent"] = True
                update_job(job["id"], mark_crash)
        if job.get("retry_notice") and not job.get("retry_notice_sent"):
            if deliver(env, job.get("user_id"), job.get("retry_notice"), job_context(job, tokens)):
                def mark_retry(item):
                    item["retry_notice_sent"] = True
                    item["retry_notice"] = ""
                update_job(job["id"], mark_retry)
                log.info("retry notice sent chars=%s", len(str(job.get("retry_notice") or "")))
        # 做到一半的当前情况不发到微信，做完再发结果。
        if job.get("phase") == "reply" and job.get("ready_reply"):
            _send_ready(env, tokens, job, outbox)
            continue
        if job.get("phase") == "run" and job.get("started_at") and not job.get("suppress_reply"):
            active = job
    return active


class Outbox(object):
    def __init__(self, env, tokens):
        self.env = env
        self.tokens = tokens
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="wechat-outbox")
        self.thread.daemon = False
        self.hint = None
        self.hint_for = ""

    def start(self):
        self.thread.start()

    def close(self):
        self.stop.set()
        self.thread.join(5)
        self._stop_hint()

    def _run(self):
        while not self.stop.is_set():
            try:
                ensure_worker()
                active = process_outbox_once(self.env, self.tokens, self)
                self._sync_hint(active)
            except Exception as exc:
                log.error("outbox failed: %s", type(exc).__name__)
            self.stop.wait(0.5)

    def _stop_hint(self):
        hint = self.hint
        self.hint = None
        self.hint_for = ""
        if hint is not None:
            hint.close()

    def _sync_hint(self, job):
        if not job:
            if self.hint is not None:
                self._stop_hint()
            return
        if self.hint_for == job.get("id") and self.hint is not None:
            return
        self._stop_hint()
        user_id = job["user_id"]
        context = job_context(job, self.tokens)
        base = (self.env.get("WEIXIN_BASE_URL") or ILINK_BASE_URL).rstrip("/")
        hint = TypingHint(base, self.env["WEIXIN_TOKEN"], user_id, context or None)
        hint.start()
        self.hint = hint
        self.hint_for = job.get("id") or ""


def notice_targets(env, jobs):
    names = set(pairing_users())
    home = str(env.get("WEIXIN_HOME_CHANNEL") or "").strip()
    if home:
        names.add(home)
    for job in jobs:
        if job.get("user_id"):
            names.add(str(job["user_id"]))
    return [user for user in sorted(names) if user and allowed(env, user)]


def restart_text(reason, jobs):
    pending = [job for job in jobs if not job.get("suppress_reply") and job.get("phase") != "dropped"]
    if not pending:
        return "网关已恢复。原因：%s。当前没有未完成的任务。" % reason
    shown = "、".join(clip(job.get("text"), 12) for job in pending[:3])
    suffix = "" if len(pending) <= 3 else " 等"
    ready = sum(1 for job in pending if job.get("phase") == "reply" and job.get("ready_reply"))
    running = len(pending) - ready
    if running and ready:
        return "网关已恢复。原因：%s。%s 条仍由原来的 WorkBuddy 接着做，不重新开始；%s 条结果即将发出：%s%s。" % (
            reason, running, ready, shown, suffix)
    if ready:
        return "网关已恢复。原因：%s。%s 条已做完，正在把结果发出：%s%s。" % (reason, ready, shown, suffix)
    return "网关已恢复。原因：%s。%s 条仍由原来的 WorkBuddy 接着做，不会重新开始：%s%s。" % (
        reason, running, shown, suffix)


def detect_reason():
    running = read_json(state_home() / "running.json") or {}
    pid = as_int(running.get("pid"))
    if pid and pid != os.getpid() and not pid_alive(pid):
        return "进程异常退出"
    last = read_json(state_home() / "last-exit.json") or {}
    return str(last.get("reason") or "").strip()


def startup_reason():
    parts = []
    detected = detect_reason()
    if detected:
        parts.append(detected)
    extra = os.environ.get("WPI_RESTART_REASON", "").strip()
    if extra and extra not in parts:
        parts.append(extra)
    return "；".join(parts) if parts else "网关启动"


def mark_running():
    atomic_write(state_home() / "running.json", {"pid": os.getpid(), "started_at": time.time()})


def mark_exit():
    atomic_write(state_home() / "last-exit.json", {"reason": EXIT_REASON["reason"], "at": time.time()})
    try:
        (state_home() / "running.json").unlink()
    except OSError:
        pass


def on_term(signum, frame):
    EXIT_REASON["reason"] = "收到停止信号"
    raise KeyboardInterrupt


def mark_resume(jobs):
    for job in jobs:
        if job.get("phase") == "dropped" or job.get("suppress_reply"):
            continue

        def edit(item, _job_id=job["id"]):
            item["resume"] = True

        update_job(job["id"], edit)


def wb_success_mtime():
    """WorkBuddy 登录成功标记文件的修改时间；未登录返回 0。"""
    flag = state_home() / "wblogin" / "logged_in.flag"
    try:
        return flag.stat().st_mtime
    except OSError:
        return 0.0


def _wb_notify_sent_file(mtime):
    return state_home() / (".wblogin-notice-%s.sent" % int(mtime))


def wb_login_notify_once(env, tokens):
    """WorkBuddy 登录成功后主动微信告知绑定用户（每个登录会话只发一次）。
    没这步用户点完登录链接后不知道后端好了没、能不能用。"""
    mtime = wb_success_mtime()
    if not mtime:
        return  # 还没登录
    sent_file = _wb_notify_sent_file(mtime)
    if sent_file.exists():
        return  # 本会话已通知过
    text = ("✅ WorkBuddy 登录成功！后端已就绪。\n\n"
            "现在直接在微信里发消息就能对话了 🎉")
    sent = False
    for user_id in notice_targets(env, {}):
        try:
            if deliver(env, user_id, text, tokens.get(user_id) or ""):
                sent = True
        except Exception as exc:
            log.error("wb login notice failed user=%s: %s", user_id, type(exc).__name__)
    if sent:
        try:
            sent_file.write_text("notified", encoding="utf-8")
        except OSError:
            pass
        log.info("wb login notice sent")


def start_wb_login_watcher(env, tokens):
    """后台线程：轮询 WorkBuddy 登录态，登录成功且未通知过时主动微信告知。"""
    def _run():
        while True:
            try:
                wb_login_notify_once(env, tokens)
            except Exception as exc:
                log.error("wb login watcher error: %s", type(exc).__name__)
            time.sleep(5)
    t = threading.Thread(target=_run, name="wblogin-notify")
    t.daemon = True
    t.start()


def announce(env, tokens, reason, jobs):
    # 限频：短时间内频繁重启时，只发一条恢复通知，避免轰炸。
    # 若有未完成任务需告知（结果即将发出），则不受限频限制，保证用户能收到结果。
    now = time.time()
    throttle_file = state_home() / "last-notice.json"
    last = read_json(throttle_file) or {}
    pending = [job for job in jobs if not job.get("suppress_reply") and job.get("phase") != "dropped"]
    has_result = any(job.get("phase") == "reply" and job.get("ready_reply") for job in pending)
    last_ts = float(last.get("ts") or 0)
    quiet_secs = 900  # 15 分钟内的重复重启不再发通知
    if last_ts and (now - last_ts) < quiet_secs and not has_result:
        log.info("restart notice throttled (last %.0fs ago, reason=%s), skip", now - last_ts, reason)
        atomic_write(throttle_file, {"ts": now, "reason": reason, "throttled": True})
        return
    text = restart_text(reason, jobs)
    targets = notice_targets(env, jobs)
    for user_id in targets:
        deliver(env, user_id, text, tokens.get(user_id) or "")
    atomic_write(throttle_file, {"ts": now, "reason": reason})
    log.info("restart notice users=%s jobs=%s reason=%s", len(targets), len(jobs), reason)


def remember_context(env, tokens, item):
    context = str(item.get("context_token") or "").strip()
    user_id = item.get("user_id")
    if context and user_id:
        tokens[user_id] = context
        save_context_token(env["WEIXIN_ACCOUNT_ID"], user_id, context)


def main():
    os.umask(0o077)
    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    gateway_lock_fd = _hold_gateway_lock()
    if gateway_lock_fd is None:
        raise SystemExit(0)  # 已有网关实例在跑，本副本退出，避免重复发送
    env = load_env()
    for key in ("WEIXIN_TOKEN", "WEIXIN_ACCOUNT_ID"):
        if not str(env.get(key) or "").strip():
            raise SystemExit("missing " + key)
    base = (env.get("WEIXIN_BASE_URL") or ILINK_BASE_URL).rstrip("/")
    account_id = env["WEIXIN_ACCOUNT_ID"]
    for _k, _v in env.items():
        if _k and _v is not None:
            os.environ[_k] = str(_v)
    reason = startup_reason()
    mark_running()
    tokens = load_context_tokens(account_id)
    jobs = load_jobs()
    mark_resume(jobs)
    jobs = load_jobs()
    worker_pid = ensure_worker()
    outbox = Outbox(env, tokens)
    outbox.start()
    log.info("wechat-workbuddy gateway started state=%s jobs=%s worker=%s", state_home(), len(jobs), worker_pid)
    try:
        announce(env, tokens, reason, jobs)
        start_wb_login_watcher(env, tokens)
        sync_buf = load_sync_buf(account_id)
        failures = 0
        while True:
            ensure_worker()
            try:
                response = get_updates(base, env["WEIXIN_TOKEN"], sync_buf)
            except KeyboardInterrupt:
                break
            except Exception as exc:
                failures += 1
                log.error("poll error (%s): %s", failures, type(exc).__name__)
                time.sleep(min(30, 5 * failures))
                continue
            failures = 0
            if is_session_expired(response):
                log.error("session not ready, slow poll")
                time.sleep(60)
                continue
            if is_rate_limited(response):
                log.warning("getupdates rate limited")
                time.sleep(5)
                continue
            ret, errcode = codes(response)
            if ret != 0 or errcode != 0:
                log.warning("getupdates ret=%s errcode=%s", ret, errcode)
                time.sleep(5)
                continue
            items = []
            for message in response.get("msgs") or []:
                try:
                    item = ingest(env, message)
                except Exception as exc:
                    log.error("queue failed: %s", type(exc).__name__)
                    continue
                if item:
                    items.append(item)
            new_buf = str(response.get("get_updates_buf") or "")
            if new_buf and new_buf != sync_buf:
                sync_buf = new_buf
                save_sync_buf(account_id, sync_buf)
            for item in items:
                remember_context(env, tokens, item)
                if item.get("kind") != "command":
                    continue
                try:
                    handle_command(env, tokens, item)
                except Exception as exc:
                    log.error("command failed: %s", type(exc).__name__)
    finally:
        mark_exit()
        outbox.close()


if __name__ == "__main__":
    main()

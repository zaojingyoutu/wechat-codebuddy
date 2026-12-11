#!/usr/bin/env python3
"""CodeBuddy(WorkBuddy) CLI 控制器。

保留 WorkBuddyController 类名与旧接口符号，让 codebuddy_worker.py
的 import 一行都不用改。底层从 pi RPC 换成 codebuddy CLI：
  · 每条消息跑一次 `codebuddy -p <消息> --output-format json`
  · 用 --resume <sessionId> 在同一会话里延续上下文
  · fallback 链换成 codebuddy 支持的多模型（混元/DeepSeek/GLM）
"""
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

# ── 与 pi_controller 对齐的导出符号 ─────────────────────────────────
DEFAULT_MODEL_ID = "hy4flash-free"

# codebuddy 多模型 fallback 链（全部为免费/订阅可跑的模型）。
# tier0=主模型 hy4flash-free，限流/失败时逐级升。
FALLBACK_CHAIN = [
    "deepseek-v4.1-flash",   # tier1：DeepSeek，稳定
    "glm-5.3-flash",         # tier2：智谱 GLM，快
    "hy4std",                # tier3：混元标准版，最后兜底
]
FALLBACK_MODEL = FALLBACK_CHAIN[0]   # 兼容旧引用
FALLBACK_THRESHOLD = 2
FALLBACK_RESET_AFTER = 2

# 确定性限流/配额特征（codebuddy 报错里可能出现的）
_RATE_LIMIT_SIGNS = ("tpm/rpm", "tpm exhausted", "rpm exhausted", "rate_limit",
                     "rate limit", "quota_exceeded", "quotaexceeded", "429",
                     "overloaded", "请求过于频繁", "额度", "配额")

_CODEBUDDY_BIN = shutil.which("codebuddy") or "/usr/local/lib/node_modules/@tencent-ai/codebuddy-code/bin/codebuddy"
PROMPT_TIMEOUT_S = 120


def is_rate_limit_note(note):
    """判断错误备注是否为限流/配额类。"""
    text = str(note or "").lower()
    return any(sig in text for sig in _RATE_LIMIT_SIGNS)


def is_vision_capable(model_id):
    """codebuddy 走 -p 文本模式，不支持读图（图片由网关 main.py 用视觉 API 单独描述）。

    返回 False 让图片消息不误路由——fallback 升级时图片消息封顶在纯文本 tier。
    """
    return False


def message_has_image(text):
    """图片消息在 job.text 里由 main.py 注入 [收到图片： 标记。"""
    return bool(text) and "[收到图片：" in str(text)


def has_tool_capability(model_id):
    """codebuddy 全模型都有 sandbox/bash 工具能力。"""
    return True


# ── fallback 状态（复用 codebuddy_worker 已有的读写逻辑）────────────────────
def _fallback_path():
    return Path(__file__).resolve().parent / "state" / "fallback.json"


def load_fallback_state():
    try:
        data = json.loads(_fallback_path().read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        return data
    except (OSError, ValueError):
        return {}


def write_fallback_state(state):
    try:
        _fallback_path().parent.mkdir(parents=True, exist_ok=True)
        tmp = _fallback_path().with_name(_fallback_path().name + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(tmp), str(_fallback_path()))
    except Exception:
        pass


def current_fallback_tier():
    try:
        return max(0, int(load_fallback_state().get("tier") or 0))
    except (TypeError, ValueError):
        return 0


def current_fallback_model():
    tier = current_fallback_tier()
    if tier <= 0:
        return ""
    return FALLBACK_CHAIN[min(tier, len(FALLBACK_CHAIN)) - 1]


def reset_fallback():
    if _fallback_path().exists():
        try:
            _fallback_path().unlink()
        except OSError:
            pass


def is_fallback_active():
    return current_fallback_tier() > 0


def resolve_model():
    """读 state/model.json（用户 /model 设的），否则用 fallback tier 对应模型，否则默认。"""
    primary = ""
    try:
        path = Path(__file__).resolve().parent / "state" / "model.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        primary = str(data.get("model") or "").strip()
    except (OSError, ValueError):
        pass
    if not primary:
        primary = os.environ.get("WPI_PI_MODEL", "").strip()
    if not primary or primary == DEFAULT_MODEL_ID:
        fb = current_fallback_model()
        if fb:
            return fb
    return primary or DEFAULT_MODEL_ID


def get_model_error_note(controller):
    """从 controller._notes 里挑出模型/网络级错误。"""
    notes = getattr(controller, "_notes", None) or []
    for item in notes:
        text = str(item or "").strip()
        if not text or text in ("模型返回了错误",):
            continue
        if "上下文压缩失败" in text:
            continue
        return text
    return ""


def absorb_model_error(notes, err):
    """用接口原文替换改写过的失败说明。"""
    note = str(err or "").strip()
    if not note:
        return [str(item).strip() for item in notes if str(item or "").strip()]
    kept = []
    for item in notes:
        item_text = str(item or "").strip()
        if not item_text or item_text in ("模型返回了错误",) or item_text in note:
            continue
        kept.append(item_text)
    if note not in kept:
        kept.append(note)
    return kept


class PiTimeout(Exception):
    def __init__(self, partial):
        Exception.__init__(self, "codebuddy timeout")
        self.partial = partial or ""


class PiInterrupted(Exception):
    def __init__(self, partial):
        Exception.__init__(self, "codebuddy interrupted")
        self.partial = partial or ""


def _clip(text, limit):
    text = str(text or "").replace("\r", "").strip()
    if len(text) <= limit:
        return text
    return "前面已省略。\n" + text[-limit:]


class WorkBuddyController(object):
    """CodeBuddy CLI 控制器（WorkBuddyController 类名以复用 worker）。"""

    def __init__(self, pi_path=None, cwd=None, log_path=None, session_path=None):
        self.codebuddy_path = pi_path or _CODEBUDDY_BIN
        self.cwd = cwd or str(Path(__file__).resolve().parent)
        self.log_path = Path(log_path or (Path(__file__).resolve().parent / "codebuddy.log"))
        self.session_path = Path(session_path) if session_path else None
        self.proc = None
        self.session_id = ""
        self.tool_seq = 0
        self.live_text = ""
        self.current_model = ""
        self._notes = []

    # ── 生命周期 ────────────────────────────────────────────────────
    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def ensure(self):
        # codebuddy -p 是按次调用，无需常驻进程。这里仅确保 model 已解析。
        if not self.current_model:
            self.current_model = resolve_model() or DEFAULT_MODEL_ID

    def restart(self):
        self.close()

    def new_session(self):
        """清除对话上下文，重置 session（对应 /new）。"""
        self.session_id = ""
        self._notes = []
        if self.session_path and self.session_path.exists():
            try:
                self.session_path.unlink()
            except OSError:
                pass

    def close(self):
        """结束当前 codebuddy 会话。proc 是上次调用的已退出进程，仅清理引用。"""
        proc = self.proc
        self.proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    # ── 状态行 ──────────────────────────────────────────────────────
    def activity(self):
        if self.live_text:
            return self.live_text
        model = self.current_model or resolve_model() or DEFAULT_MODEL_ID
        return "正在调用 WorkBuddy（%s）…" % model

    def _status_line(self):
        return self.activity()

    # ── 核心：跑一次 codebuddy -p ───────────────────────────────────
    def prompt(self, message, timeout=None, slow_after=None, on_slow=None, report_retry=None):
        self.ensure()
        model = resolve_model() or DEFAULT_MODEL_ID
        self.current_model = model
        self.live_text = ""
        self._notes = []
        self.tool_seq = 0

        args = [self.codebuddy_path, "-p", str(message),
                "--model", model, "--output-format", "json"]
        if self.session_id:
            args += ["--resume", self.session_id]
        # cwd 指向网关目录，让 codebuddy 加载本目录 AGENTS.md（若配了）
        env = os.environ.copy()
        env.setdefault("CODEBUDDY_IS_SANDBOX", "1")

        log = logging.getLogger("wechat-workbuddy.controller")
        log.info("codebuddy prompt model=%s resume=%s", model, bool(self.session_id))

        try:
            proc = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=self.cwd,
                env=env,
                bufsize=0,
            )
            self.proc = proc
        except OSError as exc:
            self._notes.append("启动 codebuddy 失败：%s" % exc)
            raise PiInterrupted("")

        deadline = time.time() + (timeout or PROMPT_TIMEOUT_S)
        stdout_data = b""
        slow_fired = False
        try:
            while True:
                if time.time() >= deadline:
                    proc.kill()
                    self._notes.append("codebuddy 超时（%ss）" % (timeout or PROMPT_TIMEOUT_S))
                    raise PiTimeout(self.live_text)
                if slow_after and not slow_fired and time.time() >= time.time() + 0 and on_slow:
                    # 简单处理：不精确计时，交给 worker 层。此处忽略。
                    pass
                chunk = proc.stdout.read(4096)
                if chunk:
                    stdout_data += chunk
                if proc.poll() is not None:
                    # 进程结束，读完剩余
                    rest = proc.stdout.read()
                    if rest:
                        stdout_data += rest
                    break
                time.sleep(0.1)
        except PiTimeout:
            raise
        except OSError as exc:
            self._notes.append("codebuddy IO 错误：%s" % exc)
            raise PiInterrupted(self.live_text)

        return_code = proc.poll()
        raw = stdout_data.decode("utf-8", "replace").strip()
        if not raw:
            self._notes.append("codebuddy 无输出（exit=%s）" % return_code)
            raise PiInterrupted("")

        reply, sess_id, err_note = self._parse_json_output(raw)
        if sess_id:
            self.session_id = sess_id
        if err_note:
            self._notes = absorb_model_error(self._notes, err_note)
        self.live_text = reply
        return reply

    def _parse_json_output(self, raw):
        """解析 codebuddy --output-format json 的数组输出。

        返回 (reply_text, session_id, error_note)。
        最后一个元素是 {type:"result", result:..., session_id:...}。
        """
        try:
            arr = json.loads(raw)
        except (ValueError, TypeError):
            # 不是 JSON，原样返回
            return raw, "", ""
        if not isinstance(arr, list) or not arr:
            return str(raw), "", ""
        reply = ""
        session_id = ""
        err_note = ""
        for item in reversed(arr):
            if not isinstance(item, dict):
                continue
            if item.get("type") == "result":
                reply = str(item.get("result") or "").strip()
                session_id = str(item.get("session_id") or "") or session_id
                is_err = bool(item.get("is_error"))
                if is_err:
                    err_note = str(item.get("result") or "codebuddy 报错").strip()
                break
        if not reply:
            # 退回：拼接所有 assistant 文本
            texts = []
            for item in arr:
                if isinstance(item, dict) and item.get("role") == "assistant":
                    content = item.get("content")
                    if isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "text":
                                texts.append(block.get("text") or "")
                    elif isinstance(content, str):
                        texts.append(content)
            reply = "\n".join(t for t in texts if t).strip()
        return reply, session_id, err_note

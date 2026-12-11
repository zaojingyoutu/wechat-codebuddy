#!/usr/bin/env python3
"""微信 ClawBot(iLink) 扫码绑定 —— 生成二维码 + 轮询绑定 + 自动填 state/.env。

用法：
  python3 wxpair.py pair     完整流程（生成二维码 → 终端显示 + 存 PNG → 轮询 → 绑定成功填 .env）
  python3 wxpair.py qr       只生成二维码（存 PNG + 打印 URL），不轮询
  python3 wxpair.py status   查上次绑定状态（读 state/wxpair/ 下文件）
  python3 wxpair.py check    机器可读：已绑定输出 yes，否则 no

协议端点（逆向 openilink-sdk-php，与本网关 ilink 同源）：
  GET https://ilinkai.weixin.qq.com/ilink/bot/get_bot_qrcode?bot_type=3
      → {qrcode, qrcode_img_content(URL), ret}
  GET https://ilinkai.weixin.qq.com/ilink/bot/get_qrcode_status?qrcode=<key>
      → {status: wait|scaned|scaned_but_redirect|expired|confirmed, ...}
      confirmed 时返回 bot_token / ilink_bot_id / baseurl → 绑定成功。
登录前无需 Authorization，只需 common 头（iLink-App-Id / ClientVersion / X-WECHAT-UIN）。
"""
import base64
import json
import os
import secrets
import sys
import time
import urllib.request
from pathlib import Path

PROJECT = Path(__file__).resolve().parent
STATE = PROJECT / "state" / "wxpair"
ENV_PATH = PROJECT / "state" / ".env"
STATE.mkdir(parents=True, exist_ok=True)

BASE = "https://ilinkai.weixin.qq.com"
CLIENT_VERSION = str((2 << 16) | (2 << 8) | 0)  # 131584，与 weixin_client.py 一致
BOT_TYPE = "3"
QR_PNG = STATE / "qrcode.png"
QR_KEY_FILE = STATE / "qrcode_key.txt"
RESULT_FILE = STATE / "bind_result.json"
PENDING_LOGIN = STATE / "pending_login_url.txt"   # 待推送的 WorkBuddy 登录链接（绑定后缓存，等用户回消息时由网关带 token 发）

MAX_REFRESH = 5        # 二维码过期后最多刷新次数
POLL_TIMEOUT_MS = 35   # 长轮询单次超时（秒）
OVERALL_TIMEOUT = 480  # 整个绑定流程最长等待（秒）


def _common_headers():
    uin = base64.b64encode(
        str(int.from_bytes(secrets.token_bytes(4), "big")).encode()
    ).decode()
    return {
        "iLink-App-Id": "bot",
        "iLink-App-ClientVersion": CLIENT_VERSION,
        "X-WECHAT-UIN": uin,
    }


def _get(url, timeout):
    req = urllib.request.Request(url, headers=_common_headers(), method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_qrcode():
    """调 get_bot_qrcode，返回 {qrcode, url}。"""
    data = _get(BASE + "/ilink/bot/get_bot_qrcode?bot_type=" + BOT_TYPE, 20)
    if int(data.get("ret", -1)) != 0:
        raise RuntimeError("get_bot_qrcode 失败: %s" % data)
    return data["qrcode"], data["qrcode_img_content"]


def make_qr_png(url, out_png):
    """把 URL 编码成二维码 PNG。"""
    import qrcode
    img = qrcode.make(url)
    img.save(str(out_png))


def make_qr_ascii(url):
    """终端 ASCII 二维码（可选，无 qrcode 模块时忽略）。"""
    try:
        import qrcode
        qr = qrcode.QRCode(border=1)
        qr.add_data(url)
        qr.make(fit=True)
        qr.print_ascii(invert=True)
    except Exception:
        pass


def poll_status(qrcode_key):
    """轮询 get_qrcode_status 直到 confirmed / expired超限 / 超时。返回 result dict。"""
    deadline = time.time() + OVERALL_TIMEOUT
    refresh = 0
    while time.time() < deadline:
        try:
            data = _get(BASE + "/ilink/bot/get_qrcode_status?qrcode=" + qrcode_key,
                        POLL_TIMEOUT_MS)
        except Exception:
            time.sleep(2)
            continue
        status = str(data.get("status") or "wait")
        if status == "confirmed":
            return {
                "connected": True,
                "bot_token": data.get("bot_token") or "",
                "bot_id": data.get("ilink_bot_id") or "",
                "base_url": data.get("baseurl") or BASE,
                "user_id": data.get("ilink_user_id") or "",
            }
        if status == "expired":
            refresh += 1
            if refresh > MAX_REFRESH:
                return {"connected": False, "message": "二维码过期次数过多"}
            # 刷新二维码
            qrcode_key, url = fetch_qrcode()
            QR_KEY_FILE.write_text(qrcode_key, encoding="utf-8")
            make_qr_png(url, QR_PNG)
            print("\n[二维码已过期，已刷新第 %d 次，请重新扫描]" % refresh, file=sys.stderr)
            make_qr_ascii(url)
            continue
        if status == "scaned":
            print("…已扫码，请在微信中确认…", file=sys.stderr)
        # wait / scaned_but_redirect 等继续轮询
        time.sleep(2)
    return {"connected": False, "message": "绑定超时"}


def _upsert_env(key, value):
    """把 key=value 写进 state/.env（已存在则更新，否则追加）。"""
    value = str(value).strip().strip("'\"")
    lines = []
    if ENV_PATH.exists():
        lines = ENV_PATH.read_text(encoding="utf-8").splitlines()
    found = False
    for i, line in enumerate(lines):
        if line.startswith(key + "="):
            lines[i] = "%s=%s" % (key, value)
            found = True
            break
    if not found:
        lines.append("%s=%s" % (key, value))
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _add_to_whitelist(user_id):
    """把扫码人 user_id 写进 state/pairing/weixin-approved.json，网关才放行。
    格式：dict，key=user_id（与 main.py pairing_users() 对齐）。已存在则不覆盖备注。"""
    if not user_id:
        return
    approved = PROJECT / "state" / "pairing" / "weixin-approved.json"
    approved.parent.mkdir(parents=True, exist_ok=True)
    data = {}
    if approved.exists():
        try:
            data = json.loads(approved.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
    if user_id not in data:
        data[user_id] = {"name": "扫码绑定人", "added": "wxpair"}
    approved.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                        encoding="utf-8")


def save_bind(result):
    """绑定成功 → 填 state/.env + 自动加白名单 + 写 RESULT_FILE。"""
    _upsert_env("WEIXIN_TOKEN", result["bot_token"])
    _upsert_env("WEIXIN_ACCOUNT_ID", result["bot_id"])
    if result.get("base_url"):
        _upsert_env("WEIXIN_BASE_URL", result["base_url"])
    # 自动把扫码人加进放行白名单（否则网关 skip message, sender not paired）
    _add_to_whitelist(result.get("user_id"))
    RESULT_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                           encoding="utf-8")


def _write_result(result):
    """写 bind_result.json，但【失败结果不覆盖已有成功绑定】。
    防止用户重跑时绑定超时，把之前成功的绑定（及 .env 凭证）白白清掉。"""
    if result.get("connected"):
        RESULT_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                               encoding="utf-8")
        return
    # 失败：若已有成功绑定，保留旧的，不覆盖
    try:
        if RESULT_FILE.exists() and json.loads(RESULT_FILE.read_text(encoding="utf-8")).get("connected"):
            print("⚠️  本次绑定未成功（%s），但检测到已有成功绑定，已保留不覆盖。" % result.get("message"),
                  file=sys.stderr)
            return
    except Exception:
        pass
    RESULT_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                           encoding="utf-8")


def cmd_pair(send_image_path=None):
    """完整绑定流程。send_image_path 非空时把二维码 PNG 拷到该路径（供网关 send-media）。"""
    qrcode_key, url = fetch_qrcode()
    QR_KEY_FILE.write_text(qrcode_key, encoding="utf-8")
    make_qr_png(url, QR_PNG)
    if send_image_path:
        try:
            Path(send_image_path).write_bytes(QR_PNG.read_bytes())
        except Exception:
            pass
    print("请用微信扫描二维码完成绑定（二维码图片：%s）" % QR_PNG, file=sys.stderr)
    make_qr_ascii(url)
    result = poll_status(qrcode_key)
    _write_result(result)
    if result.get("connected"):
        save_bind(result)
        print("✅ 绑定成功！BotID=%s" % result["bot_id"], file=sys.stderr)
        print("已把 WEIXIN_TOKEN / WEIXIN_ACCOUNT_ID 写入 %s" % ENV_PATH, file=sys.stderr)
    else:
        print("❌ 绑定失败：%s" % result.get("message"), file=sys.stderr)
    return result


def cmd_qr(send_image_path=None):
    qrcode_key, url = fetch_qrcode()
    QR_KEY_FILE.write_text(qrcode_key, encoding="utf-8")
    make_qr_png(url, QR_PNG)
    if send_image_path:
        try:
            Path(send_image_path).write_bytes(QR_PNG.read_bytes())
        except Exception:
            pass
    return url


def _env_has_wx_creds():
    """state/.env 里三个核心微信凭证是否都非空（真正的绑定凭证来源）。"""
    if not ENV_PATH.exists():
        return False
    for key in ("WEIXIN_TOKEN", "WEIXIN_BASE_URL", "WEIXIN_ACCOUNT_ID"):
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            if line.startswith(key + "="):
                if line.split("=", 1)[1].strip().strip("'\""):
                    break
                return False
        else:
            return False
    return True


def _is_bound():
    """已绑定 = bind_result 记录 connected，或 .env 凭证齐全（兜底，防结果文件被超时误覆盖）。"""
    if RESULT_FILE.exists():
        try:
            if json.loads(RESULT_FILE.read_text(encoding="utf-8")).get("connected"):
                return True
        except Exception:
            pass
    return _env_has_wx_creds()


def cmd_status():
    if RESULT_FILE.exists():
        r = json.loads(RESULT_FILE.read_text(encoding="utf-8"))
        if r.get("connected"):
            return "✅ 已绑定 BotID=%s（%s）" % (r.get("bot_id"), RESULT_FILE)
        return "❌ 上次绑定失败：%s" % r.get("message")
    return "❓ 还没发起绑定。微信发 /wxpair 或终端跑 python3 wxpair.py pair"


def _send_wx_text(user_id, text):
    """daemon 直接用 send_text 给 user_id 发微信（绑定后已有 token，不依赖网关进程）。"""
    try:
        sys.path.insert(0, str(PROJECT))
        import weixin_client as wc
        env = {}
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            k, _, v = line.partition("=")
            env[k.strip()] = v.strip().strip("'\"")
        base = (env.get("WEIXIN_BASE_URL") or wc.ILINK_BASE_URL).rstrip("/")
        result = wc.send_text(base, env["WEIXIN_TOKEN"], user_id, text)
        r, _ = wc.codes(result)
        return int(r) == 0
    except Exception as exc:
        print("发微信失败：%s" % exc, file=sys.stderr)
        return False


def _start_gateway():
    """后台拉起网关 main.py（daemon 模式用，不阻塞绑定进程）。"""
    import subprocess
    log = open(PROJECT / "gateway.log", "ab")
    subprocess.Popen(
        [sys.executable, "-u", str(PROJECT / "main.py")],
        cwd=str(PROJECT), stdout=log, stderr=log,
        stdin=subprocess.DEVNULL,
    )


def cmd_daemon():
    """一键流程：出二维码 → 轮询绑定 → 绑定成功后【直接把 WorkBuddy 登录链接发到微信】→ 起网关。
    用户全程只做：扫一次码、点一次链接。不再需要发 /wblogin。"""
    print("【第 1/3 步】生成微信绑定二维码…", file=sys.stderr)
    qrcode_key, url = fetch_qrcode()
    QR_KEY_FILE.write_text(qrcode_key, encoding="utf-8")
    make_qr_png(url, QR_PNG)
    print("\n" + "━" * 40, file=sys.stderr)
    print("请用【要绑定的微信】扫下面二维码 → 点「确认绑定」", file=sys.stderr)
    print("（二维码图片：%s，终端看不清就打开它扫）" % QR_PNG, file=sys.stderr)
    print("━" * 40 + "\n", file=sys.stderr)
    make_qr_ascii(url)

    print("【第 2/3 步】等待你扫码绑定（最多 8 分钟，过期自动刷新二维码）…", file=sys.stderr)
    result = poll_status(qrcode_key)
    _write_result(result)
    if not result.get("connected"):
        print("❌ 绑定失败：%s" % result.get("message"), file=sys.stderr)
        return result
    save_bind(result)
    user_id = result.get("user_id") or ""
    print("✅ 绑定成功！BotID=%s" % result["bot_id"], file=sys.stderr)
    print("   已把 token 写进 state/.env + 把你加进白名单", file=sys.stderr)

    # 绑定成功：直接把绑定结果 + WorkBuddy 登录链接合成一条发到微信（不再要求发 /wblogin）
    print("\n" + "━" * 40, file=sys.stderr)
    print("【第 3/3 步】准备 WorkBuddy 登录链接…", file=sys.stderr)
    print("━" * 40, file=sys.stderr)
    login_part = ""
    wb_ready = False  # wblogin 是否成功 import（防末尾引用未定义变量崩溃）
    try:
        sys.path.insert(0, str(PROJECT))
        import wblogin
        wb_ready = True
        if wblogin.is_logged_in():
            login_part = ("\nWorkBuddy 已登录过，不用再登录。"
                          "现在直接发条消息就能聊天 🎉")
        else:
            wblogin.run_daemon_background()
            url = wblogin.wait_for_url(45)
            if url:
                # 缓存链接，等用户回消息时由网关（带 context_token）发出去
                PENDING_LOGIN.write_text(url, encoding="utf-8")
                login_part = ("\n\n🔗 最后一步，登录 WorkBuddy 后端：\n"
                              "👉 请在当前微信里回复任意一条消息（比如「登录」），"
                              "我会立刻把登录链接发给你。\n"
                              "（链接已就绪，回消息即达）")
                print("\n" + "━" * 40, file=sys.stderr)
                print("📌 关键一步：请拿起【刚才扫码的微信】，给 bot 回复任意一条消息", file=sys.stderr)
                print("   （比如发个「登录」）。回复后登录链接会立刻发到你微信。", file=sys.stderr)
                print("   （登录链接不能由 bot 主动发，必须等你回一条消息触发）", file=sys.stderr)
                print("━" * 40 + "\n", file=sys.stderr)
            else:
                login_part = ("\n\n⚠️ 登录链接没抓到。请在微信里回复「/wblogin」重试。")
                print("⚠️  登录链接没抓到。请在微信里回复「/wblogin」重试。", file=sys.stderr)
    except Exception as exc:
        print("获取登录链接失败：%s" % exc, file=sys.stderr)
        login_part = "\n\n⚠️ 登录链接获取失败。请在微信里回复「/wblogin」重试。"

    if user_id:
        # 绑定成功提示（不带链接——没有 context_token 时 bot 发长消息会静默丢失；
        # 链接缓存在 PENDING_LOGIN，等用户回消息时由网关带 token 发出）
        msg = ("🎉 微信绑定成功！BotID：%s\n\n" % result["bot_id"] + login_part)
        try:
            _send_wx_text(user_id, msg)
        except Exception as exc:
            print("绑定提示发送失败（不影响，回消息会收到链接）：%s" % exc, file=sys.stderr)
    _start_gateway()
    print("🚀 网关已启动。", file=sys.stderr)
    if wb_ready and not wblogin.is_logged_in():
        print("👉 现在去微信给 bot 回一条消息 → 收到登录链接 → 点开登录 → 即可对话。", file=sys.stderr)
    elif wb_ready:
        print("✅ WorkBuddy 已登录，直接在微信发消息就能对话。", file=sys.stderr)
    # 前台保持（供 start.sh 持续盯日志）；Ctrl+C 退出
    try:
        while True:
            time.sleep(30)
    except KeyboardInterrupt:
        pass
    return result


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "pair"
    # 可选第二个参数：二维码 PNG 输出路径（供网关 send-media 用）
    img_out = sys.argv[2] if len(sys.argv) > 2 else None
    if cmd == "pair":
        cmd_pair(img_out)
    elif cmd == "qr":
        print(cmd_qr(img_out))
    elif cmd == "daemon":
        cmd_daemon()
    elif cmd == "status":
        print(cmd_status())
    elif cmd == "check":
        ok = _is_bound()
        print("yes" if ok else "no")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()

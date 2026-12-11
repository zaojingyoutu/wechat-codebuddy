#!/usr/bin/env python3
"""WorkBuddy(CodeBuddy) CLI 登录流程 —— 微信入口版。

用法（两条路径）：
  1. 抓登录链接：python3 wblogin.py url
     → 起持久 daemon 跑 codebuddy 过 trust + 抓登录链接，打印链接后进程保持存活等回调。
  2. 查登录状态：python3 wblogin.py status
     → 检查凭据是否已落盘（用户在浏览器点链接登录后回调写入）。
  3. 完整流程（供 worker 调用）：python3 wblogin.py flow
     → 起 daemon 抓链接，返回给微信；凭据落盘由 daemon 自己检测并写状态文件。

原理见知识库：CodeBuddy CLI 登录机制-无二维码-URL回调-pty抓登录链接法。
关键：登录期间 codebuddy 进程绝不能退出，所以要起持久 daemon。
"""
import os
import pty
import re
import select
import signal
import sys
import time
from pathlib import Path

STATE_DIR = Path(__file__).resolve().parent / "state" / "wblogin"
STATE_DIR.mkdir(parents=True, exist_ok=True)
DAEMON_OUT = STATE_DIR / "daemon.out.log"
URL_FILE = STATE_DIR / "login_url.txt"
SUCCESS_FILE = STATE_DIR / "logged_in.flag"
AUTH_DIR = Path.home() / ".local/share/CodeBuddyExtension/Data/Public/auth"

LOGIN_URL_RE = re.compile(
    r"https://copilot\.tencent\.com/login\?platform=CLI&state=[^\s&]+&version=[\d.]+"
)


def _vis(s):
    return re.sub(r"[\x00-\x08\x0b-\x1f]", "", re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", s))


def auth_files():
    """返回凭据目录里的文件列表（登录成功后会生成 .info 文件）。"""
    try:
        return [f for f in os.listdir(AUTH_DIR)
                if os.path.isfile(os.path.join(AUTH_DIR, f))]
    except OSError:
        return []


def is_logged_in():
    return bool(auth_files())


def run_daemon_background():
    """起持久 daemon（nohup 后台），它自动过 trust + 抓链接 + 等凭据落盘。"""
    daemon_script = STATE_DIR / "_daemon.py"
    daemon_script.write_text(_DAEMON_SRC, encoding="utf-8")
    # 清旧状态
    for f in (URL_FILE, SUCCESS_FILE, DAEMON_OUT):
        if f.exists():
            f.unlink()
    # 后台起 daemon
    pid = os.fork()
    if pid == 0:
        # 子进程：脱离终端，重定向输出
        os.setsid()
        with open(DAEMON_OUT, "wb") as out:
            os.dup2(out.fileno(), 1)
            os.dup2(out.fileno(), 2)
        os.execvp(sys.executable, [sys.executable, str(daemon_script)])
    # 父进程返回
    return pid


def wait_for_url(timeout=40):
    """等 daemon 抓到登录链接（最多 timeout 秒）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if URL_FILE.exists():
            return URL_FILE.read_text(encoding="utf-8").strip()
        time.sleep(1)
    return ""


def flow():
    """完整流程：起 daemon → 等链接 → 返回链接文本（发给微信）。"""
    if is_logged_in():
        return "WorkBuddy 已经登录过了，不用重新登录。"
    run_daemon_background()
    url = wait_for_url(40)
    if not url:
        return ("WorkBuddy 登录链接没抓到（daemon 可能还在启动）。\n"
                "稍等 30 秒再发一次 /wblogin，或看日志：%s" % DAEMON_OUT)
    return ("🔗 WorkBuddy 登录链接（点开用微信/手机号登录）：\n\n%s\n\n"
            "⚠️ 点开登录后，凭据会自动写回本机。登录完成后发「/wbstatus」确认。" % url)


def status():
    if is_logged_in():
        files = ", ".join(auth_files())
        return "✅ WorkBuddy 已登录（凭据：%s）" % files
    if URL_FILE.exists():
        url = URL_FILE.read_text(encoding="utf-8").strip()
        return ("⏳ 还没登录。上次生成的登录链接（可能已过期，过期就重新 /wblogin）：\n\n%s" % url)
    return "❓ 还没发起登录。发 /wblogin 获取登录链接。"


# ── daemon 源码（写进 state/wblogin/_daemon.py 再后台执行）────────────
_DAEMON_SRC = r'''
import os, pty, time, select, re, signal, sys
STATE = os.path.dirname(os.path.abspath(__file__))
URL_FILE = os.path.join(STATE, "login_url.txt")
SUCCESS_FILE = os.path.join(STATE, "logged_in.flag")
OUT_LOG = os.path.join(STATE, "daemon.out.log")
AUTH_DIR = os.path.expanduser("~/.local/share/CodeBuddyExtension/Data/Public/auth")
LOGIN_URL_RE = re.compile(r"https://copilot\.tencent\.com/login\?platform=CLI&state=[^\s&]+&version=[\d.]+")

def vis(s):
    return re.sub(r"[\x00-\x08\x0b-\x1f]", "", re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", s))

# TUI 里长 URL 会被终端宽度换行截断（state=xxx 中间断行），导致整行正则匹配失败。
# 解法：把可见文本的换行/空格全部去掉，再匹配 URL。
def urltext(s):
    return re.sub(r"[\s]+", "", vis(s))

# 抓登录 URL：优先从去换行文本里匹配
LOGIN_URL_RE = re.compile(r"https://copilot\.tencent\.com/login\?platform=CLI&state=[^&\s]+&version=[\d.]+")

os.chdir(os.path.expanduser("~"))
pid, fd = pty.fork()
if pid == 0:
    os.environ["TERM"] = "xterm-256color"
    os.environ.setdefault("CODEBUDDY_IS_SANDBOX", "1")
    os.execvp("codebuddy", ["codebuddy"])

buf = b""
def pump(sec):
    global buf
    end = time.time() + sec
    while time.time() < end:
        r, _, _ = select.select([fd], [], [], 0.2)
        if r:
            try:
                d = os.read(fd, 65536)
                if not d:
                    return
                buf += d
            except OSError:
                return

# 等 trust 界面就绪 + 过掉（充分等待 + 连发回车）
pump(12)
for _ in range(3):
    os.write(fd, b"\r")
    pump(4)
    if "Trust folder" not in vis(buf.decode("utf-8", "replace")):
        break

# 抓登录 URL（去换行后匹配，绕过 TUI 换行截断）
url = ""
for _ in range(30):
    pump(1)
    m = LOGIN_URL_RE.search(urltext(buf.decode("utf-8", "replace")))
    if m:
        url = m.group(0)
        break
if url:
    open(URL_FILE, "w").write(url)

# 保持存活等用户浏览器回调写凭据（最多 10 分钟）
deadline = time.time() + 600
while time.time() < deadline:
    pump(3)
    try:
        files = [f for f in os.listdir(AUTH_DIR) if os.path.isfile(os.path.join(AUTH_DIR, f))]
    except OSError:
        files = []
    if files:
        open(SUCCESS_FILE, "w").write("logged_in")
        break
    # 也检测屏幕是否离开 Waiting for auth
    tail = vis(buf.decode("utf-8", "replace"))[-1500:]
    if url and "Waiting for auth" not in tail:
        open(SUCCESS_FILE, "w").write("logged_in")
        break

open(OUT_LOG, "w").write(vis(buf.decode("utf-8", "replace"))[-4000:])
'''


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "flow"
    if cmd == "url":
        if is_logged_in():
            print("已登录")
            return
        run_daemon_background()
        url = wait_for_url(40)
        print(url or "（没抓到链接，看 %s）" % DAEMON_OUT)
    elif cmd == "status":
        print(status())
    elif cmd == "flow":
        print(flow())
    elif cmd == "check":
        # 给 worker 轮询用：只输出 是否登录
        print("yes" if is_logged_in() else "no")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""独立于微信轮询的 Pi 进程。网关退出不杀这里。结果写回 state/pending/。"""
import fcntl
import logging
import os
import sys
import threading
import time
from pathlib import Path

from codebuddy_controller import (
    WorkBuddyController,
    PiInterrupted,
    DEFAULT_MODEL_ID,
    FALLBACK_CHAIN,
    FALLBACK_RESET_AFTER,
    FALLBACK_THRESHOLD,
    current_fallback_model,
    current_fallback_tier,
    get_model_error_note,
    is_rate_limit_note,
    is_vision_capable,
    message_has_image,
    load_fallback_state,
    reset_fallback,
    write_fallback_state,
)
from main import (
    as_int,
    atomic_write,
    clip,
    load_jobs,
    pid_alive,
    slow_after_s,
    state_home,
    take_control,
    update_job,
)

# main 不导出这个上限，避免和网关的慢提示混在一起。进程自己退出才接着做。
MAX_ATTEMPTS = 3
COMMANDS = ("/help", "/status", "/new", "/stop", "/killwb", "停", "重启", "当前模型", "查看环境变量")
# WorkBuddy 登录命令：worker 直接跑 wblogin.py 结果回发，不交给模型
WB_COMMANDS = ("/wblogin", "/wbstatus")
# 微信扫码绑定命令：生成二维码发微信 + 查绑定状态
WXPAIR_COMMANDS = ("/wxpair", "/wxpairstatus")
# 绑定后待推送的登录链接缓存（wxpair 写、worker 读后删；带 context_token 发送才必达）
_PENDING_LOGIN_FILE = Path(__file__).resolve().parent / "state" / "wxpair" / "pending_login_url.txt"
_PENDING_LOGIN_TTL = 30 * 60   # 30 分钟过期，防旧链接误拦后续消息


def _take_pending_login():
    """取并清掉待推送的登录链接（原子：读到即删）。过期/无文件返回空。"""
    try:
        if not _PENDING_LOGIN_FILE.exists():
            return ""
        if time.time() - _PENDING_LOGIN_FILE.stat().st_mtime > _PENDING_LOGIN_TTL:
            _PENDING_LOGIN_FILE.unlink(missing_ok=True)
            return ""
        url = _PENDING_LOGIN_FILE.read_text(encoding="utf-8").strip()
        _PENDING_LOGIN_FILE.unlink(missing_ok=True)
        return url
    except Exception:
        return ""

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("wechat-pi-worker")


def fail_text():
    return "这条任务连续 %s 次都没有做完，已先停下。再发一次就会重新开始。" % MAX_ATTEMPTS


def retry_wait_text(attempt, total, wait_s):
    return "模型刚才没有返回内容，可能是被限流了。%s 秒后自动重试（第 %s/%s 次）。这条先不用回。" % (
        wait_s, attempt, total)


MEDIA_NOTE = (
    "\n\n[系统说明，不要原样复述] 你在一个微信网关后面。用户发来的图片/视频/文件/语音已经下载到本机，"
    "路径写在下面方括号里，可用文件工具读取。如果要回传文件（图片、视频、文档），"
    "在回复里单独一行写 [send-media] 文件的绝对路径，网关会把它作为媒体发出去；"
    "纯文字直接写即可，不要提这条说明。"
)


def prompt_for(job):
    text = job["text"]
    if not int(job.get("attempts") or 0):
        return text + MEDIA_NOTE
    partial = str(job.get("last_partial") or "").strip()
    extra = ""
    if partial:
        extra = "\n\n上一次输出到这里：\n%s" % partial[-1500:]
    return "用户的原话：\n%s\n\n上一次执行进程退出了。请只继续还没做完的部分，不要重复已经生效的操作。%s%s" % (
        text, extra, MEDIA_NOTE)


def _hold_lock():
    path = state_home() / "worker.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        log.info("worker already running")
        return None
    return fd


class Worker(object):
    def __init__(self):
        session_path = state_home() / "pi-session.jsonl"
        # cwd 指向网关目录，让 pi 加载本目录 AGENTS.md（持久指令：常用工具+微信排版+记忆纪律），
        # 不再只读 ~/.pi/agent/AGENTS.md。否则长期记忆放错层，session 一清就忘。
        gateway_dir = str(Path(__file__).resolve().parent)
        self.wb = WorkBuddyController(session_path=str(session_path), cwd=gateway_dir)
        self._lock_fd = None
        self._summary_job = ""
        self._next_summary_at = 0
        self._announced_partial = None
        self._written_partial = None
        self._beat_partial = ""
        self._beat_tools = 0
        self._stall_count = 0

    def _publish(self, current):
        proc = self.wb.proc
        worker_pid = 0
        if proc is not None and proc.poll() is None:
            worker_pid = proc.pid
        atomic_write(state_home() / "worker.json", {
            "pid": os.getpid(),
            "worker_pid": worker_pid,
            "current_job": current or "",
            "updated_at": time.time(),
        })

    def _next_job(self):
        for job in load_jobs():
            if job.get("suppress_reply") or job.get("phase") in ("reply", "dropped"):
                continue
            text = str(job.get("text") or "").strip()
            if text in COMMANDS or text == "/env" or text.startswith("/env "):
                continue
            owner = as_int(job.get("worker_pid"))
            if owner and owner != os.getpid() and pid_alive(owner):
                continue
            return job
        return None

    def _reload(self, job_id):
        for job in load_jobs():
            if job.get("id") == job_id:
                return job
        return None

    def _note_orphan(self, job):
        owner = as_int(job.get("worker_pid"))
        if not owner or owner == os.getpid() or pid_alive(owner) or job.get("orphan_handled"):
            return self._reload(job["id"]) or job

        def edit(item):
            if item.get("orphan_handled") or item.get("phase") in ("reply", "dropped"):
                return
            item["orphan_handled"] = True
            item["attempts"] = int(item.get("attempts") or 0) + 1
            item["crash_notice_sent"] = False
            item["crash_notice"] = "处理「%s」时执行进程退出了，正在接着做完（第 %s 次）。这不是超时重做。" % (
                clip(item.get("text")), int(item["attempts"]) + 1)

        update_job(job["id"], edit)
        return self._reload(job["id"]) or job

    def _mark_dropped(self, job_id):
        def edit(item):
            item["phase"] = "dropped"
            item["suppress_reply"] = True
            item["ready_reply"] = ""
            item["retry_notice"] = ""
        update_job(job_id, edit)

    def _mark_reply(self, job_id, reply):
        def edit(item):
            if item.get("suppress_reply") or item.get("phase") == "dropped":
                return
            item["phase"] = "reply"
            item["ready_reply"] = reply
            item["finished_at"] = time.time()
            item["retry_notice"] = ""
        update_job(job_id, edit)

    def _mark_crash(self, job, partial):
        attempts = int(job.get("attempts") or 0) + 1

        def edit(item):
            if item.get("suppress_reply") or item.get("phase") == "dropped":
                return
            item["attempts"] = attempts
            item["last_partial"] = partial or item.get("last_partial") or ""
            item["orphan_handled"] = True
            if attempts < MAX_ATTEMPTS:
                item["crash_notice_sent"] = False
                item["crash_notice"] = "处理「%s」时 Pi 进程退出了，正在接着做完（第 %s 次）。这不是超时重做。" % (
                    clip(item.get("text")), attempts + 1)
            else:
                item["phase"] = "reply"
                item["ready_reply"] = fail_text()
                item["finished_at"] = time.time()

        update_job(job["id"], edit)
        return attempts

    def _prompt_once(self, job):
        box = {}

        def report_retry(attempt, total, wait_s):
            latest = self._reload(job.get("id") or "") or {}
            if latest.get("suppress_reply") or latest.get("phase") != "run":
                return

            def edit(item):
                item["retry_notice"] = retry_wait_text(attempt, total, wait_s)
                item["retry_notice_sent"] = False

            update_job(job.get("id"), edit)
            log.info("retry notice attempt=%s/%s wait=%ss", attempt, total, wait_s)

        def target():
            try:
                current = self._reload(job["id"]) or job
                # 不设硬超时：长任务（几小时）只要还在动（出输出/调工具）就让它跑完。
                # 卡死靠 stall 检测（_stall_count）+ 用户手动「停」/「/killwb」兜底，
                # 而不是按时间一刀切——否则会误杀正常长任务。
                box["reply"] = self.wb.prompt(prompt_for(current), timeout=None, report_retry=report_retry)
            except PiInterrupted as exc:
                box["partial"] = exc.partial or ""
                box["interrupted"] = True
            except Exception as exc:
                box["partial"] = ""
                box["interrupted"] = True
                box["error"] = type(exc).__name__
                log.warning("pi prompt failed: %s", type(exc).__name__)

        thread = threading.Thread(target=target, name="pi-prompt")
        thread.start()
        killed = False
        while thread.is_alive():
            self._publish(job["id"])
            self._sync_partial(job)
            op = take_control()
            if op in ("stop", "new"):
                killed = True
                if op == "new":
                    self.wb.new_session()
                else:
                    self.wb.close()
            thread.join(0.3)
        thread.join()
        self._publish(job["id"])
        self._sync_partial(job)
        return killed, box

    def _tool_moves(self):
        try:
            return int(getattr(self.wb, "tool_seq", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def _sync_partial(self, job):
        partial = self.wb.live_text or ""
        started = float(job.get("started_at") or 0)
        job_id = job.get("id") or ""
        if not started or not job_id:
            return
        now = time.time()
        if self._summary_job != job_id:
            self._summary_job = job_id
            self._next_summary_at = started + slow_after_s()
            self._announced_partial = None
            self._written_partial = None
            self._beat_partial = ""
            self._beat_tools = 0
            self._stall_count = 0
        due = now >= self._next_summary_at
        if not due and partial == self._written_partial:
            return
        tools = self._tool_moves()
        progressed = partial != self._beat_partial or tools != self._beat_tools
        same = bool(due and self._announced_partial is not None and not progressed)
        if due:
            if progressed:
                self._stall_count = 0
            else:
                self._stall_count += 1
            self._beat_partial = partial
            self._beat_tools = tools
            self._next_summary_at = now + slow_after_s()
            self._announced_partial = partial
            if self._stall_count >= 3 and self._stall_count % 3 == 0:
                log.info("no progress beats=%s job=%s", self._stall_count, job_id[:8])
        self._written_partial = partial
        stall_count = self._stall_count
        # 当前活动（工具名+命令），无条件同步：即使 pi 没吐正文（纯重连/长工具），
        # 进度查询也能看到正在执行什么，而不是笼统的"仍在做"。
        try:
            activity = self.wb.activity() or ""
        except Exception:
            activity = partial or ""

        def edit(item):
            if item.get("suppress_reply") or item.get("phase") != "run":
                return
            if partial:
                item["last_partial"] = partial[-4000:]
            if activity:
                item["activity"] = str(activity)[-500:]
            if due:
                item["situation_seq"] = int(item.get("situation_seq") or 0) + 1
                item["situation_at"] = now
                item["situation_same"] = same
                item["stall_count"] = stall_count
                item["last_partial"] = (partial or item.get("last_partial") or "")[-4000:]

        update_job(job_id, edit)
    def _observe_outcome(self, box, has_image=False):
        """根据本次 prompt 结果维护主/备模型分级（tier）切换。

        tier 0=主模型，N=FALLBACK_CHAIN[N-1]。升级条件（满足其一）：
          · 主模型连续失败 FALLBACK_THRESHOLD 次
          · 本次错误是确定性限流/配额（tpm/rpm/429/quota）→ 立即升，不等阈值
        已在最高 tier 就不再升（等限流窗口过去）；备用连续成功 FALLBACK_RESET_AFTER 次切回主模型。
        含图片的消息只能路由到支持视觉的模型：升级时跳过（或封顶在）纯文本 tier，
        因为 deepseek 等纯文本模型收到图只会输出空，切过去也白搭。
        返回 'to_fallback' / 'to_primary' / None 便于日志。
        失败判定：模型报错 note、或进程中断/无产出（box 无 reply）。
        """
        try:
            reply = (box.get("reply") or "").strip()
            interrupted = bool(box.get("interrupted"))
            err_note = get_model_error_note(self.wb)
            rate_limited = is_rate_limit_note(err_note)
            failed = bool(err_note) or interrupted or not reply
            state = load_fallback_state()
            tier = current_fallback_tier()
            max_tier = len(FALLBACK_CHAIN)
            if not failed:
                if tier > 0:
                    ok = int(state.get("ok_streak") or 0) + 1
                    if ok >= FALLBACK_RESET_AFTER:
                        reset_fallback()
                        self.wb.close()
                        log.info("备用模型(tier%s %s)连续成功 %s 次，切回主模型 %s",
                                 tier, current_fallback_model() or "?", ok, DEFAULT_MODEL_ID)
                        return "to_primary"
                    state["active"] = True
                    state["ok_streak"] = ok
                    state["fail_streak"] = 0
                    write_fallback_state(state)
                    return None
                # tier==0 主模型成功：清失败计数
                if state.get("fail_streak"):
                    state["fail_streak"] = 0
                    write_fallback_state(state)
                return None
            # —— 本次失败 ——
            fails = int(state.get("fail_streak") or 0) + 1
            # 升级条件：限流立即升；否则连续失败达阈值才升
            should_escalate = rate_limited or fails >= FALLBACK_THRESHOLD
            # 图片消息只能升到支持视觉的 tier：算出视觉可用 tier 的上限，越过它就不升
            if has_image:
                vision_cap = 0
                for idx, m in enumerate(FALLBACK_CHAIN, start=1):
                    if is_vision_capable(m):
                        vision_cap = idx
                if vision_cap == 0:
                    # 链里没有任何视觉模型：图片消息不降级，留在当前 tier 等主模型恢复
                    should_escalate = False
                elif tier >= vision_cap:
                    should_escalate = False
            if should_escalate and tier < max_tier:
                new_tier = tier + 1
                target = FALLBACK_CHAIN[new_tier - 1]
                state["active"] = True
                state["tier"] = new_tier
                state["ok_streak"] = 0
                state["fail_streak"] = fails
                state["switched_at"] = time.time()
                write_fallback_state(state)
                self.wb.close()  # 下次 prompt 自动用新 tier 的模型重启
                reason = "限流" if rate_limited else "连续失败 %s 次" % fails
                log.warning("主模型%s，升到 tier%s %s（%s）",
                            reason, new_tier, target, (err_note or "无产出")[:120])
                return "to_fallback"
            # 未达升级条件，或已在最高 tier（等窗口过去）：只累计失败，不再换
            state["active"] = tier > 0
            state["ok_streak"] = 0
            state["fail_streak"] = fails
            write_fallback_state(state)
            return None
        except Exception as exc:
            log.warning("observe_outcome failed: %s", type(exc).__name__)
            return None

    def _run_one(self, job):
        job_id = job["id"]
        retried_tier = 0  # 已免费重试过的 tier；tier 严格递增且有链长上限，不会死循环
        while True:
            current = self._reload(job_id)
            if not current or current.get("suppress_reply") or current.get("phase") in ("reply", "dropped"):
                return
            if int(current.get("attempts") or 0) >= MAX_ATTEMPTS:
                self._mark_reply(job_id, fail_text())
                return

            def claim(item):
                if item.get("suppress_reply") or item.get("phase") == "dropped":
                    return
                item["phase"] = "run"
                item["worker_pid"] = os.getpid()
                if not item.get("started_at"):
                    item["started_at"] = time.time()

            update_job(job_id, claim)
            current = self._reload(job_id)
            if not current or current.get("suppress_reply") or current.get("phase") in ("reply", "dropped"):
                return
            log.info("run chars=%s attempts=%s", len(str(current.get("text") or "")), int(current.get("attempts") or 0))
            killed, box = self._prompt_once(current)
            if killed:
                self._mark_dropped(job_id)
                log.info("stopped by user job=%s", job_id[:8])
                return
            latest = self._reload(job_id)
            if not latest or latest.get("suppress_reply") or latest.get("phase") == "dropped":
                return
            switched = self._observe_outcome(box, has_image=message_has_image(current.get("text")))
            cur_tier = current_fallback_tier()
            if switched == "to_fallback" and cur_tier > retried_tier:
                # 刚升到更高 tier（换了新模型），失败的这个结果作废，免费重试一次（用新 tier 模型跑）
                retried_tier = cur_tier
                log.info("switched to tier%s, retrying job=%s on %s",
                         cur_tier, job_id[:8], current_fallback_model() or "?")
                continue
            # 再失败就走下面 _mark_crash 累加 attempts，避免主备都拒这条时死循环
            # switched == "to_primary"：备用跑成功且已切回主模型，本条结果仍有效，往下正常发
            if box.get("reply"):
                self._mark_reply(job_id, box["reply"])
                log.info("reply ready chars=%s", len(box["reply"]))
                return
            partial = box.get("partial") or ""
            attempts = self._mark_crash(latest, partial)
            log.info("pi exited attempts=%s", attempts)
            if attempts >= MAX_ATTEMPTS:
                return
            time.sleep(0.2)

    def _idle_control(self):
        op = take_control()
        if op == "new":
            self.wb.new_session()
            self._publish("")
            log.info("session cleared by /new")
        elif op == "model":
            self.wb.close()
            self._publish("")
            log.info("pi restarted to apply model from /model")
        return op

    def serve(self):
        self._lock_fd = _hold_lock()
        if self._lock_fd is None:
            return 0
        self._publish("")
        log.info("pi worker started pid=%s", os.getpid())
        while True:
            self._idle_control()
            job = self._next_job()
            if not job:
                self._publish("")
                time.sleep(0.4)
                continue
            job = self._note_orphan(job)
            if not job or job.get("phase") in ("reply", "dropped"):
                continue
            # WorkBuddy 登录命令：worker 直接执行 wblogin.py 结果回发，不走模型
            wb_text = str(job.get("text") or "").strip()
            if wb_text in WB_COMMANDS:
                self._run_wb_command(job)
                continue
            if wb_text in WXPAIR_COMMANDS:
                self._run_wxpair_command(job)
                continue
            # 绑定后待领登录链接：用户回任意消息即领（此刻才有 context_token，必达）
            pending = _take_pending_login()
            if pending:
                self._mark_reply(job["id"],
                    "🔗 WorkBuddy 登录链接（点开用微信登录）：\n\n%s\n\n"
                    "登录完成后直接发条消息就能聊天 🎉" % pending)
                continue
            if int(job.get("attempts") or 0) >= MAX_ATTEMPTS and not job.get("ready_reply"):
                self._mark_reply(job["id"], fail_text())
                continue
            self._run_one(job)

    def _run_wb_command(self, job):
        """处理 /wblogin /wbstatus：跑 wblogin.py，结果直接作为回复。"""
        import subprocess
        job_id = job["id"]
        cmd = str(job.get("text") or "").strip()
        sub = "flow" if cmd == "/wblogin" else "status"
        try:
            out = subprocess.run(
                [sys.executable, "-u", str(Path(__file__).resolve().parent / "wblogin.py"), sub],
                capture_output=True, text=True, timeout=120,
                cwd=str(Path(__file__).resolve().parent),
            )
            reply = (out.stdout or "").strip() or (out.stderr or "").strip() or "（无输出）"
        except subprocess.TimeoutExpired:
            reply = "WorkBuddy 登录流程超时了（120s）。请重发一次 /wblogin。"
        except Exception as exc:
            reply = "WorkBuddy 登录命令出错：%s" % exc
        self._mark_reply(job_id, reply)

    def _run_wxpair_command(self, job):
        """处理 /wxpair /wxpairstatus：微信扫码绑定。
        /wxpair 生成二维码 PNG，回复里带 [send-media] 把图发到微信让用户扫。
        /wxpairstatus 查绑定结果。
        """
        import subprocess
        job_id = job["id"]
        cmd = str(job.get("text") or "").strip()
        here = Path(__file__).resolve().parent
        if cmd == "/wxpairstatus":
            try:
                out = subprocess.run(
                    [sys.executable, "-u", str(here / "wxpair.py"), "status"],
                    capture_output=True, text=True, timeout=30, cwd=str(here),
                )
                reply = (out.stdout or "").strip() or (out.stderr or "").strip() or "（无输出）"
            except Exception as exc:
                reply = "wxpairstatus 出错：%s" % exc
            self._mark_reply(job_id, reply)
            return
        # /wxpair：只生成二维码（不轮询，轮询由 /wxpairstatus 查）
        qr_png = here / "state" / "wxpair" / "qrcode.png"
        try:
            out = subprocess.run(
                [sys.executable, "-u", str(here / "wxpair.py"), "qr", str(qr_png)],
                capture_output=True, text=True, timeout=60, cwd=str(here),
            )
            url = (out.stdout or "").strip()
            if not qr_png.exists():
                reply = "❓ 微信绑定二维码生成失败。" + ((out.stderr or "").strip())
            else:
                reply = ("📲 微信扫码绑定（用要关联的微信扫）：\n\n"
                         "扫下面二维码 → 点「确认绑定」。\n"
                         "绑完后发 /wxpairstatus 查结果（成功会自动把 token 写进配置）。\n\n"
                         "[send-media] %s" % qr_png)
        except subprocess.TimeoutExpired:
            reply = "生成二维码超时了，请重发 /wxpair。"
        except Exception as exc:
            reply = "微信绑定命令出错：%s" % exc
        self._mark_reply(job_id, reply)


def main():
    os.umask(0o077)
    worker = Worker()
    return worker.serve()


if __name__ == "__main__":
    sys.exit(main() or 0)

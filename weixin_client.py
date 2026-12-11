#!/usr/bin/env python3
"""iLink 文本与多媒体收发。协议在本文件，只用标准库（AES 优先用 cryptography，否则回退纯实现）。"""
from __future__ import print_function

import base64
import hashlib
import json
import logging
import threading
import mimetypes
import os
import re
import secrets
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ILINK_BASE_URL = "https://ilinkai.weixin.qq.com"
CHANNEL_VERSION = "2.2.0"
CLIENT_VERSION = str((2 << 16) | (2 << 8) | 0)  # 131584
ITEM_TEXT = 1
ITEM_IMAGE = 2
ITEM_VOICE = 3
ITEM_FILE = 4
ITEM_VIDEO = 5
MSG_TYPE_BOT = 2
MSG_STATE_FINISH = 2
# getuploadurl 的 media_type，与 item_list 条目 type 是两套编号。
MEDIA_IMAGE, MEDIA_VIDEO, MEDIA_FILE, MEDIA_VOICE = 1, 2, 3, 4
WEIXIN_CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"
EP_GET_UPLOAD_URL = "ilink/bot/getuploadurl"
# 入站条目 type -> (item 键, 默认文件名, 中文标签)
INBOUND_MEDIA = {
    ITEM_IMAGE: ("image_item", "image.jpg", "图片"),
    ITEM_VOICE: ("voice_item", "voice.silk", "语音"),
    ITEM_FILE: ("file_item", "document.bin", "文件"),
    ITEM_VIDEO: ("video_item", "video.mp4", "视频"),
}
# 出站：media_type -> (item type, item 键)
OUTBOUND_ITEM = {
    MEDIA_IMAGE: (ITEM_IMAGE, "image_item"),
    MEDIA_VIDEO: (ITEM_VIDEO, "video_item"),
    MEDIA_FILE: (ITEM_FILE, "file_item"),
    MEDIA_VOICE: (ITEM_VOICE, "voice_item"),
}
_CDN_ALLOWLIST = frozenset({
    "novac2c.cdn.weixin.qq.com", "ilinkai.weixin.qq.com", "wx.qlogo.cn",
    "thirdwx.qlogo.cn", "res.wx.qq.com", "mmbiz.qpic.cn", "mmbiz.qlogo.cn"})
LONG_POLL_TIMEOUT_S = 50
API_TIMEOUT_S = 15
SESSION_EXPIRED = -14
RATE_LIMIT = -2
STALE_ERRMSG = {"unknown error", "prepare failed"}
CHUNK_LEN = 2000
CHUNK_DELAY_S = 1.5
TYPING_START = 1
TYPING_STOP = 2
CONFIG_TIMEOUT_S = 10


def state_home():
    override = os.environ.get("WPI_STATE_DIR", "").strip()
    path = Path(override) if override else Path(__file__).resolve().parent / "state"
    return path


def account_dir():
    path = state_home() / "weixin" / "accounts"
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(state_home()), 0o700)
        os.chmod(str(path.parent), 0o700)
        os.chmod(str(path), 0o700)
    except OSError:
        pass
    return path


def load_env(path=None):
    path = Path(path or (state_home() / ".env"))
    env = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        env[key.strip()] = value
    return env


def _headers(token, body):
    uin = base64.b64encode(
        str(int.from_bytes(secrets.token_bytes(4), "big")).encode()
    ).decode()
    return {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "Authorization": "Bearer " + token,
        "Content-Length": str(len(body.encode("utf-8"))),
        "X-WECHAT-UIN": uin,
        "iLink-App-Id": "bot",
        "iLink-App-ClientVersion": CLIENT_VERSION,
    }


def _as_int(value):
    if value is None or value == "":
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def codes(resp):
    return _as_int(resp.get("ret", 0)), _as_int(resp.get("errcode", 0))


def is_session_expired(resp):
    ret, errcode = codes(resp)
    errmsg = str(resp.get("errmsg") or resp.get("msg") or "").lower()
    stale = (ret == RATE_LIMIT or errcode == RATE_LIMIT) and errmsg in STALE_ERRMSG
    return SESSION_EXPIRED in (ret, errcode) or stale


def is_rate_limited(resp):
    if is_session_expired(resp):
        return False
    ret, errcode = codes(resp)
    return ret == RATE_LIMIT or errcode == RATE_LIMIT


def ok_response(resp):
    ret, errcode = codes(resp)
    return ret == 0 and errcode == 0


def _is_timeout(exc):
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    reason = getattr(exc, "reason", None)
    return isinstance(reason, (TimeoutError, socket.timeout))


def _post(base_url, endpoint, payload, token, timeout):
    body_obj = dict(payload)
    body_obj["base_info"] = {"channel_version": CHANNEL_VERSION}
    body = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":"))
    req = urllib.request.Request(
        base_url.rstrip("/") + "/" + endpoint,
        data=body.encode("utf-8"),
        headers=_headers(token, body),
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        raise RuntimeError("iLink POST %s HTTP %s" % (endpoint, exc.code))


def get_updates(base_url, token, sync_buf):
    try:
        return _post(
            base_url,
            "ilink/bot/getupdates",
            {"get_updates_buf": sync_buf},
            token,
            LONG_POLL_TIMEOUT_S,
        )
    except Exception as exc:
        if _is_timeout(exc):
            return {"ret": 0, "errcode": 0, "msgs": [], "get_updates_buf": sync_buf}
        raise


def sync_path(account_id):
    return account_dir() / ("%s.sync.json" % account_id)


def load_sync_buf(account_id):
    path = sync_path(account_id)
    if not path.exists():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ""
    if isinstance(data, dict):
        return str(data.get("get_updates_buf") or "")
    return ""


def save_sync_buf(account_id, sync_buf):
    _atomic_write(sync_path(account_id), {"get_updates_buf": sync_buf})


def context_path(account_id):
    return account_dir() / ("%s.context-tokens.json" % account_id)


def load_context_tokens(account_id):
    path = context_path(account_id)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): value for key, value in data.items() if isinstance(value, str) and value}


def save_context_token(account_id, user_id, token):
    data = load_context_tokens(account_id)
    data[str(user_id)] = token
    _atomic_write(context_path(account_id), data)


def _atomic_write(path, payload):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(str(tmp), str(path))


def message_text(message):
    parts = []
    for item in message.get("item_list") or []:
        if item.get("type") != ITEM_TEXT:
            continue
        text = str(((item.get("text_item") or {}).get("text") or "")).strip()
        if text:
            parts.append(text)
    return "\n".join(parts).strip()


def _chunks(text):
    if not text:
        return []
    if len(text) <= CHUNK_LEN:
        return [text]
    return [text[i:i + CHUNK_LEN] for i in range(0, len(text), CHUNK_LEN)]


def _send_once(base_url, token, to_user, text, context_token):
    logging.info("_send_once WIRE thread=%s chars=%s ctx=%s", threading.current_thread().name, len(text), bool(context_token))
    # 遇限流(ret=-2)不内部重试：第一次 -2 时微信可能已收到消息，再发会导致用户收到重复。
    # 直接返回，由 deliver() 的 context_token fallback 或上层判断兜底。
    msg = {
        "from_user_id": "",
        "to_user_id": to_user,
        "client_id": str(uuid.uuid4()),
        "message_type": MSG_TYPE_BOT,
        "message_state": MSG_STATE_FINISH,
        "item_list": [{"type": ITEM_TEXT, "text_item": {"text": text}}],
    }
    if context_token:
        msg["context_token"] = context_token
    return _post(base_url, "ilink/bot/sendmessage", {"msg": msg}, token, API_TIMEOUT_S)


def get_typing_ticket(base_url, token, user_id, context_token=None):
    payload = {"ilink_user_id": user_id}
    if context_token:
        payload["context_token"] = context_token
    resp = _post(base_url, "ilink/bot/getconfig", payload, token, CONFIG_TIMEOUT_S)
    return str(resp.get("typing_ticket") or "").strip(), resp


def send_typing(base_url, token, user_id, typing_ticket, status):
    return _post(
        base_url,
        "ilink/bot/sendtyping",
        {
            "ilink_user_id": user_id,
            "typing_ticket": typing_ticket,
            "status": status,
        },
        token,
        CONFIG_TIMEOUT_S,
    )


# ---------------------------------------------------------------------------
# Markdown -> 微信个人号纯文本。微信聊天框不渲染 Markdown，且把单个回车折叠成
# 空格（只有双换行 \n\n 才分段）。参考 html2text / markdown2：块间用 \n\n。
# 处理：标题、加粗、斜体、链接、行内码、代码栅栏、表格、换行归一化。
# 安全：任何异常都回退原文，绝不因清洗失败而影响发送。可用 WPI_NO_CLEAN=1 关闭。
# ---------------------------------------------------------------------------

def _wechat_text(text):
    if not text:
        return text
    t = text

    # 1) 代码栅栏 ```lang ... ``` -> 去栅栏行，保留内容
    t = re.sub(r'(?ms)^```[^\n]*\n?', '', t)
    t = re.sub(r'(?m)^```\s*$', '', t)

    # 2) 标题 # ## ### -> 【内容】
    t = re.sub(r'(?m)^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$', r'【\1】', t)

    # 3) 链接 [text](url) -> text: url
    t = re.sub(r'\[([^\]]+)\]\(([^)]+)\)', r'\1: \2', t)

    # 4) 加粗 **x** / __x__ -> 【x】
    t = re.sub(r'\*\*(.+?)\*\*', r'【\1】', t)
    t = re.sub(r'__(.+?)__', r'【\1】', t)

    # 5) 行内码 `x` -> x
    t = re.sub(r'`([^`]+)`', r'\1', t)

    # 6) 斜体 *x* -> 「x」(在加粗之后，避免误伤)
    t = re.sub(r'(?<!\*)\*([^*\n]+)\*(?!\*)', r'「\1」', t)

    # 7) 表格：去 |---| 分隔行，| a | b | 转 · a b
    lines = t.split('\n')
    out = []
    for ln in lines:
        s = ln.strip()
        if re.match(r'^\|?[\s:\-\|]+\|?$', s) and '-' in s:
            continue
        if s.startswith('|') and s.endswith('|'):
            cells = [c.strip() for c in s.strip('|').split('|')]
            cells = [c for c in cells if c]
            out.append('· ' + '  '.join(cells))
        else:
            out.append(ln)
    t = '\n'.join(out)

    # 8) 换行归一化：连续换行 -> 恰好 \n\n；孤立单换行也 -> \n\n
    t = re.sub(r'\n{2,}', '\n\n', t)
    t = re.sub(r'(?<!\n)\n(?!\n)', '\n\n', t)
    return t.strip()


_SENT_FP = {}          # 指纹 -> 上次发送时间，进程级发送去重（最终兜底）
_SEND_FP_LOCK = threading.Lock()


def send_text(base_url, token, to_user, text, context_token=None):
    # 发送前清洗 Markdown（可关；失败回退原文）
    if not os.environ.get("WPI_NO_CLEAN"):
        try:
            cleaned = _wechat_text(text)
            if cleaned:
                text = cleaned
        except Exception as exc:
            logging.warning("_wechat_text clean failed: %s", type(exc).__name__)
    # 进程级去重：相同 目标+内容 在窗口内只发一次，拦截任何上游重复投递
    with _SEND_FP_LOCK:
        _now = time.time()
        _fp = hashlib.md5((str(to_user) + "\n" + text).encode("utf-8", "ignore")).hexdigest()
        if _now - _SENT_FP.get(_fp, 0) < 10:
            logging.info("send_text skip duplicate fp=%s chars=%s", _fp[:8], len(text))
            return {"ret": 0, "errcode": 0, "dedup": True}
        _SENT_FP[_fp] = _now
        if len(_SENT_FP) > 256:
            _cut = _now - 120
            for _k in [k for k, v in _SENT_FP.items() if v < _cut]:
                _SENT_FP.pop(_k, None)
    chunks = _chunks(text)
    if not chunks:
        raise ValueError("text must not be empty")
    last = None
    for index, chunk in enumerate(chunks):
        if index:
            time.sleep(CHUNK_DELAY_S)
        last = _send_once(base_url, token, to_user, chunk, context_token)
        if not ok_response(last):
            return last
    return last


# ---------------------------------------------------------------------------
# 多媒体：AES-128-ECB 加密 CDN。上传走 getuploadurl -> POST 密文，从 x-encrypted-param
# 取回 encrypt_query_param；下载用 encrypt_query_param 拉 CDN 再解密。
# ---------------------------------------------------------------------------

def _pkcs7_pad(data):
    pad_len = 16 - (len(data) % 16)
    return data + bytes([pad_len]) * pad_len


def _pkcs7_unpad(data):
    if not data:
        return data
    pad_len = data[-1]
    if 1 <= pad_len <= 16 and data.endswith(bytes([pad_len]) * pad_len):
        return data[:-pad_len]
    return data


def _aes_ecb_cipher(key):
    """返回 (encryptor_factory, decryptor_factory)。优先 cryptography，否则纯 Python 回退。"""
    global _AES_BACKEND
    if _AES_BACKEND == "cryptography":
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        def enc(pt):
            e = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
            return e.update(pt) + e.finalize()

        def dec(ct):
            d = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
            return d.update(ct) + d.finalize()

        return enc, dec
    return _pyaes_encrypt(key), _pyaes_decrypt(key)


_AES_BACKEND = None


def _detect_aes_backend():
    global _AES_BACKEND
    if _AES_BACKEND is None:
        try:
            import cryptography  # noqa: F401
            _AES_BACKEND = "cryptography"
        except Exception:
            _AES_BACKEND = "pure"
    return _AES_BACKEND


def aes_ecb_encrypt(plaintext, key):
    _detect_aes_backend()
    enc, _ = _aes_ecb_cipher(key)
    return enc(_pkcs7_pad(plaintext))


def aes_ecb_decrypt(ciphertext, key):
    _detect_aes_backend()
    _, dec = _aes_ecb_cipher(key)
    return _pkcs7_unpad(dec(ciphertext))


def parse_aes_key(aes_key_b64):
    """media.aes_key 是 base64；可能编码的是 16 字节密钥，或 32 字符的 hex 字符串。"""
    decoded = base64.b64decode(aes_key_b64)
    if len(decoded) == 16:
        return decoded
    text = decoded.decode("ascii", "ignore") if len(decoded) == 32 else ""
    if text and all(ch in "0123456789abcdefABCDEF" for ch in text):
        return bytes.fromhex(text)
    raise ValueError("unexpected aes_key format (%d decoded bytes)" % len(decoded))


# ---- 纯 Python AES-128-ECB 回退（无 cryptography 时用） ----
_SBOX = None
_INV_SBOX = None
_RCON = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1b, 0x36]


def _build_sbox():
    global _SBOX, _INV_SBOX
    if _SBOX is not None:
        return
    # GF(2^8) 以 0x03 为生成元，建对数/反对数表，再用仿射变换构造 S 盒。
    exp = [0] * 512
    log = [0] * 256
    x = 1
    for i in range(255):
        exp[i] = x
        log[x] = i
        x = _xtime(x) ^ x  # x *= 0x03
    for i in range(255, 512):
        exp[i] = exp[i - 255]
    sbox = [0] * 256
    mulinv = [0] * 256
    for b in range(256):
        invb = 0 if b == 0 else exp[255 - log[b]]
        mulinv[b] = invb
        r = invb
        s = r
        for _ in range(4):
            r = ((r << 1) | (r >> 7)) & 0xFF  # 循环左移 1 位
            s ^= r
        sbox[b] = s ^ 0x63
    inv = [0] * 256
    for b in range(256):
        inv[sbox[b]] = b
    _SBOX, _INV_SBOX = sbox, inv


def _xtime(a):
    return ((a << 1) ^ 0x1b) & 0xFF if (a & 0x80) else (a << 1) & 0xFF


def _mul(a, b):
    r = 0
    for _ in range(8):
        if b & 1:
            r ^= a
        a = _xtime(a)
        b >>= 1
    return r & 0xFF


def _key_expansion(key):
    _build_sbox()
    w = [list(key[i * 4:i * 4 + 4]) for i in range(4)]
    for i in range(4, 44):
        t = list(w[i - 1])
        if i % 4 == 0:
            t = [t[1], t[2], t[3], t[0]]
            t = [_SBOX[b] for b in t]
            t[0] ^= _RCON[i // 4 - 1]
        w.append([w[i - 4][k] ^ t[k] for k in range(4)])
    rk = []
    for r in range(11):
        rk.append([b for word in w[r * 4:r * 4 + 4] for b in word])
    return rk


# 状态用扁平列主序数组：state[4*c + r] = 标准矩阵第 r 行第 c 列（与 block 字节顺序一致）。

def _add_rk(state, rk):
    for i in range(16):
        state[i] ^= rk[i]


def _sub(state, box):
    for i in range(16):
        state[i] = box[state[i]]


def _shift_rows(state):
    for r in range(1, 4):
        row = [state[4 * c + r] for c in range(4)]
        row = row[r:] + row[:r]
        for c in range(4):
            state[4 * c + r] = row[c]


def _inv_shift_rows(state):
    for r in range(1, 4):
        row = [state[4 * c + r] for c in range(4)]
        row = row[-r:] + row[:-r]
        for c in range(4):
            state[4 * c + r] = row[c]


def _mix_cols(state):
    for c in range(4):
        a = [state[4 * c + r] for r in range(4)]
        state[4 * c + 0] = _mul(a[0], 2) ^ _mul(a[1], 3) ^ a[2] ^ a[3]
        state[4 * c + 1] = a[0] ^ _mul(a[1], 2) ^ _mul(a[2], 3) ^ a[3]
        state[4 * c + 2] = a[0] ^ a[1] ^ _mul(a[2], 2) ^ _mul(a[3], 3)
        state[4 * c + 3] = _mul(a[0], 3) ^ a[1] ^ a[2] ^ _mul(a[3], 2)


def _inv_mix_cols(state):
    for c in range(4):
        a = [state[4 * c + r] for r in range(4)]
        state[4 * c + 0] = _mul(a[0], 14) ^ _mul(a[1], 11) ^ _mul(a[2], 13) ^ _mul(a[3], 9)
        state[4 * c + 1] = _mul(a[0], 9) ^ _mul(a[1], 14) ^ _mul(a[2], 11) ^ _mul(a[3], 13)
        state[4 * c + 2] = _mul(a[0], 13) ^ _mul(a[1], 9) ^ _mul(a[2], 14) ^ _mul(a[3], 11)
        state[4 * c + 3] = _mul(a[0], 11) ^ _mul(a[1], 13) ^ _mul(a[2], 9) ^ _mul(a[3], 14)


def _state_from_block(block):
    return list(block)


def _block_from_state(state):
    return bytes(state)


def _pyaes_encrypt(key):
    rk = _key_expansion(key)

    def enc(block):
        state = _state_from_block(block)
        _add_rk(state, rk[0])
        for rnd in range(1, 10):
            _sub(state, _SBOX)
            _shift_rows(state)
            _mix_cols(state)
            _add_rk(state, rk[rnd])
        _sub(state, _SBOX)
        _shift_rows(state)
        _add_rk(state, rk[10])
        return _block_from_state(state)

    return enc


def _pyaes_decrypt(key):
    rk = _key_expansion(key)

    def dec(block):
        state = _state_from_block(block)
        _add_rk(state, rk[10])
        for rnd in range(9, 0, -1):
            _inv_shift_rows(state)
            _sub(state, _INV_SBOX)
            _add_rk(state, rk[rnd])
            _inv_mix_cols(state)
        _inv_shift_rows(state)
        _sub(state, _INV_SBOX)
        _add_rk(state, rk[0])
        return _block_from_state(state)

    return dec


def _assert_cdn_url(url):
    parsed = urllib.parse.urlparse(url)
    scheme = (parsed.scheme or "").lower()
    host = parsed.hostname or ""
    if scheme not in ("http", "https"):
        raise ValueError("media URL scheme %r not allowed" % scheme)
    if host not in _CDN_ALLOWLIST:
        raise ValueError("media URL host %r not in CDN allowlist" % host)


def _http_download(url, timeout):
    _assert_cdn_url(url)
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def get_upload_url(base_url, token, to_user, media_type, filekey, rawsize, rawfilemd5,
                   filesize, aeskey_hex, timeout=None):
    payload = {
        "filekey": filekey,
        "media_type": media_type,
        "to_user_id": to_user,
        "rawsize": rawsize,
        "rawfilemd5": rawfilemd5,
        "filesize": filesize,
        "no_need_thumb": True,
        "aeskey": aeskey_hex,
    }
    return _post(base_url, EP_GET_UPLOAD_URL, payload, token, timeout or API_TIMEOUT_S)


def upload_ciphertext(ciphertext, upload_url, timeout=120):
    req = urllib.request.Request(
        upload_url,
        data=ciphertext,
        headers={"Content-Type": "application/octet-stream"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        param = resp.headers.get("x-encrypted-param")
        if param:
            return param
        raise RuntimeError("CDN upload missing x-encrypted-param header")


def download_and_decrypt_media(cdn_base_url, encrypt_query_param=None, aes_key_b64=None,
                               full_url=None, timeout=90):
    if encrypt_query_param:
        url = "%s/download?encrypted_query_param=%s" % (
            cdn_base_url.rstrip("/"), urllib.parse.quote(encrypt_query_param, safe=""))
    elif full_url:
        url = full_url
    else:
        raise RuntimeError("media item had neither encrypt_query_param nor full_url")
    raw = _http_download(url, timeout)
    if aes_key_b64:
        return aes_ecb_decrypt(raw, parse_aes_key(aes_key_b64))
    return raw


def _outbound_media_type(path):
    mime = mimetypes.guess_type(str(path))[0] or ""
    lower = str(path).lower()
    if mime.startswith("image/"):
        return MEDIA_IMAGE
    if mime.startswith("video/"):
        return MEDIA_VIDEO
    if lower.endswith(".silk") and (mime.startswith("audio/") or not mime):
        return MEDIA_VOICE
    return MEDIA_FILE


def _media_item(media_type, encrypt_query_param, aes_key_for_api, **fields):
    """出站条目。media 与文件名、长度平级。漏掉 media 这一层时接口仍返回成功，微信不显示。"""
    item_type, item_key = OUTBOUND_ITEM[media_type]
    media = {
        "encrypt_query_param": encrypt_query_param,
        "aes_key": aes_key_for_api,
        "encrypt_type": 1,
    }
    return {"type": item_type, item_key: {"media": media, **fields}}


def send_media_file(base_url, token, to_user, path, context_token=None, caption=None):
    """上传并发送一个本地文件。返回 (最后一次 sendmessage 响应, media_type, 文件名)。"""
    p = Path(path)
    plaintext = p.read_bytes()
    media_type = _outbound_media_type(p)
    filekey = secrets.token_hex(16)
    aes_key = secrets.token_bytes(16)
    rawsize = len(plaintext)
    rawmd5 = hashlib.md5(plaintext).hexdigest()
    ciphertext = aes_ecb_encrypt(plaintext, aes_key)
    cdn = _cdn_base()
    up = get_upload_url(
        base_url, token, to_user, media_type, filekey, rawsize, rawmd5,
        len(ciphertext), aes_key.hex())
    if not ok_response(up):
        return up, media_type, p.name
    upload_param = str(up.get("upload_param") or "")
    upload_full = str(up.get("upload_full_url") or "")
    if upload_full:
        upload_url = upload_full
    elif upload_param:
        upload_url = "%s/upload?encrypted_query_param=%s&filekey=%s" % (
            cdn.rstrip("/"), urllib.parse.quote(upload_param, safe=""), urllib.parse.quote(filekey, safe=""))
    else:
        raise RuntimeError("getuploadurl returned neither upload_param nor upload_full_url")
    enc_param = upload_ciphertext(ciphertext, upload_url)
    # aes_key 是 base64(hex 字符串)。file_name/len/mid_size 与 media 平级，不要塞进 media，也不要补 full_url。
    aes_for_api = base64.b64encode(aes_key.hex().encode("ascii")).decode("ascii")
    if media_type == MEDIA_FILE:
        item = _media_item(media_type, enc_param, aes_for_api,
                           file_name=p.name, len=str(rawsize))
    elif media_type == MEDIA_IMAGE:
        item = _media_item(media_type, enc_param, aes_for_api,
                           mid_size=len(ciphertext))
    elif media_type == MEDIA_VIDEO:
        item = _media_item(media_type, enc_param, aes_for_api,
                           video_size=len(ciphertext), play_length=0, video_md5=rawmd5)
    else:
        item = _media_item(media_type, enc_param, aes_for_api,
                           encode_type=6, bits_per_sample=16,
                           sample_rate=24000, playtime=0)
    body_key = OUTBOUND_ITEM[media_type][1]
    body = item[body_key]
    logging.getLogger("wechat-pi").info(
        "outbound media shape type=%s fields=%s media=%s",
        item.get("type"),
        ",".join(sorted(k for k in body if k != "media")),
        ",".join(sorted(body.get("media") or {})),
    )
    if caption:
        send_text(base_url, token, to_user, caption, context_token)
        time.sleep(CHUNK_DELAY_S)
    msg = {
        "from_user_id": "",
        "to_user_id": to_user,
        "client_id": str(uuid.uuid4()),
        "message_type": MSG_TYPE_BOT,
        "message_state": MSG_STATE_FINISH,
        "item_list": [item],
    }
    if context_token:
        msg["context_token"] = context_token
    result = _post(base_url, "ilink/bot/sendmessage", {"msg": msg}, token, API_TIMEOUT_S)
    if not ok_response(result) and context_token:
        msg.pop("context_token", None)
        result = _post(base_url, "ilink/bot/sendmessage", {"msg": msg}, token, API_TIMEOUT_S)
    return result, media_type, p.name


def _cdn_base():
    return os.environ.get("WPI_CDN_BASE_URL", "").strip().rstrip("/") or WEIXIN_CDN_BASE_URL


def media_items(message):
    """列出一条入站消息里的媒体条目描述，供下载用。返回 [{item_type, item_key, filename, label, media, payload}]。"""
    out = []
    for item in message.get("item_list") or []:
        itype = item.get("type")
        spec = INBOUND_MEDIA.get(itype)
        if not spec:
            continue
        item_key, default_name, label = spec
        payload = item.get(item_key) or {}
        media = payload.get("media") or {}
        filename = str(payload.get("file_name") or default_name)
        out.append({
            "item_type": itype,
            "item_key": item_key,
            "filename": filename,
            "label": label,
            "media": media,
            "payload": payload,
        })
    return out


def download_inbound_media(message, dest_dir, cdn_base_url=None):
    """下载并解密一条入站消息里的所有媒体到 dest_dir，返回 [(label, path)]。失败的单个跳过。"""
    cdn = cdn_base_url or _cdn_base()
    results = []
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    for index, desc in enumerate(media_items(message)):
        media = desc["media"]
        try:
            aes_key_b64 = media.get("aes_key")
            if desc["item_key"] == "image_item" and desc["payload"].get("aeskey"):
                # image_item 可能在 media 块外另带一个 hex 的 aeskey。
                aes_key_b64 = base64.b64encode(
                    bytes.fromhex(str(desc["payload"].get("aeskey")))).decode("ascii") or aes_key_b64
            data = download_and_decrypt_media(
                cdn,
                encrypt_query_param=media.get("encrypt_query_param"),
                aes_key_b64=aes_key_b64,
                full_url=media.get("full_url"),
            )
            name = "%d_%s" % (int(time.time()), desc["filename"]) if index else desc["filename"]
            name = os.path.basename(name) or ("file_%d" % index)
            out_path = dest / name
            out_path.write_bytes(data)
            try:
                os.chmod(str(out_path), 0o600)
            except OSError:
                pass
            results.append((desc["label"], str(out_path)))
        except Exception:
            continue
    return results

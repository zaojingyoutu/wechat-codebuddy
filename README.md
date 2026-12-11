# wechat-codebuddy

**在微信里直接用腾讯 CodeBuddy（混元/DeepSeek/GLM/Kimi 等免费模型）—— 扫码绑定，一条命令部署，跑在你自己设备上。**

微信发消息 → CodeBuddy 后端（17 个模型可选）→ 结果回微信。

---

## 🚀 最快上手（一行命令）

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/zaojingyoutu/wechat-codebuddy/master/run.sh)
```

> 如果你的网络访问不了 raw.githubusercontent.com，用 git clone 方式：

```bash
git clone https://github.com/zaojingyoutu/wechat-codebuddy.git
cd wechat-codebuddy
bash run.sh
```

> 两种方式跑同一份 run.sh：clone 下载 → 装依赖（Node 18+ / CodeBuddy CLI ~408MB / Python qrcode/cryptography）→ 出二维码扫码 → 推 WorkBuddy 登录链接 → 起网关。

跑完自动完成：

```
bash run.sh
   ↓
首次自动装依赖（Node 18+ / CodeBuddy CLI ~408MB + Python qrcode/cryptography）
   ↓
终端显示二维码  →  微信扫码 + 点「确认绑定」
   ↓
绑定成功 → 缓存 WorkBuddy 登录链接 → 提示你回条消息
   ↓
给 bot 回任意消息（如「登录」）→ 收到登录链接 → 点开登录
   ↓
发条消息聊天 🎉
```

用户全程只做：**扫一次码、点一次链接**。

> 两个「扫码/登录」不要搞混：
> · **绑定微信 bot**：`run.sh`/`wxpair.py` 在本机**生成二维码**给微信扫（逆向 iLink 端点，本机能生成）
> · **登录 WorkBuddy**：是 URL 回调**不是二维码**，绑定后链接自动推到微信，点开登录即可（备用：`/wblogin`）

---

## 1. 系统要求

- Linux（含 Android AidLux / Termux chroot），Python 3.8+
- Node.js >= 18.20（`install.sh` 会检测，没有会提示先装）
- 能联网访问 `ilinkai.weixin.qq.com`（微信 iLink 协议）和 `copilot.tencent.com`（WorkBuddy 登录）
- 一个微信账号（用来扫码绑定 bot + 登录 WorkBuddy）

> Android 环境用 `bash run.sh` 执行（不要 `sh run.sh`，dash 不支持某些 bash 选项）。

---

## 2. 工作原理

```
┌──────────┐   iLink 协议   ┌──────────────┐   subprocess   ┌─────────────┐
│  微信 App │ ←──────────→ │  main.py     │ ────────────→ │ CodeBuddy   │
│          │   长轮询收发   │  (轮询+排队)  │               │ CLI (worker)│
└──────────┘               └──────────────┘ ←──────────── └─────────────┘
                                  │              JSON 结果        多模型
                                  ↓
                           state/pending/    （worker 写结果，main.py 发回微信）
```

- **main.py**：微信轮询（长轮询 `getupdates`）+ 消息排队 + 发回微信（`sendmessage`）
- **codebuddy_worker.py**：独立进程，按顺序跑 CodeBuddy CLI（`codebuddy -p ... --resume <session_id>`）
- **wxpair.py**：扫码绑定（逆向 iLink 端点：生成二维码 + 轮询 + 自动填凭证 + 加白名单）
- **wblogin.py**：WorkBuddy 登录（URL 回调 + 持久 daemon，登录期间 CLI 进程不退出）

**只使用 Python 标准库**（`urllib`/`json`/`subprocess`/`select`/`secrets`），不引入 aiohttp。

---

## 3. 微信命令

| 命令 | 作用 |
|------|------|
| `/help` | 显示帮助（网关本地回答，不调模型） |
| `/status` | 网关状态（模型/会话/队列） |
| `/model` | 查看当前模型 |
| `/model <名称>` | 切换模型（如 `/model glm-5.4`） |
| `/env` | 查看环境变量（敏感项只显示长度） |
| `/new` 或「重启」 | 结束当前会话，下一条消息开新会话 |
| `/stop` 或「停」 | 停止正在做的这条，不重做 |
| `/wxpair` | 重新扫码绑定微信（生成二维码发到微信） |
| `/wxpairstatus` | 查询绑定结果 |
| `/wblogin` | 重新登录 WorkBuddy（链接过期时用） |
| `/wbstatus` | 查询 WorkBuddy 登录状态 |
| `/send <文件路径>` | 发本机文件到微信 |

---

## 4. 模型

默认 `hy4flash-free`（腾讯混元，免费，每天自动重置额度）。`/model` 可切 17 个模型：

**混元系列**：hy4flash-free（默认）/ hy4std / hy4flash

**DeepSeek**：deepseek-v4.1-flash / deepseek-v4-pro

**GLM**：glm-5.4 / glm-5.3 / glm-5.3-flash / glm-5.2

**Kimi**：kimi-k3.1-pro / kimi-k3-1 / kimi-k2.8-preview

**其他**：minimax-m4 / minimax-m3.1-flash / step-5 / mimo-v2.6-pro / space-bunny

限流/连续失败时自动 fallback：`hy4flash-free` → `deepseek-v4.1-flash` → `glm-5.3-flash` → `hy4std`。

---

## 5. 文件结构

```
wechat-codebuddy/
├── run.sh                   # ★★ 唯一用户入口（装依赖+绑定+起网关，一条命令）
├── install.sh               # 内部安装脚本（run.sh 自动调用）
├── start.sh                 # 内部启动脚本（备用）
├── main.py                  # 微信轮询 + 排队 + 发回
├── codebuddy_worker.py      # worker 循环（跑 WorkBuddy，接命令）
├── codebuddy_controller.py  # ★ 后端控制器（调 CodeBuddy CLI）
├── wblogin.py               # ★ WorkBuddy 登录（URL 回调 + 持久 daemon）
├── wxpair.py                # ★ 扫码绑定（逆向端点）
├── weixin_client.py         # 微信 iLink 收发协议
├── monitor.sh               # 看守（cron 每 5 分拉起 main.py）
├── requirements.txt         # cryptography + qrcode
├── state/
│   ├── .env                 # 微信凭证（wxpair 扫码后自动填）
│   ├── pairing/             # 白名单（wxpair 自动写 weixin-approved.json）
│   ├── weixin/accounts/     # 游标
│   ├── wblogin/             # 登录 daemon 状态
│   ├── wxpair/              # 扫码绑定状态（qrcode.png 等）
│   └── pending/             # 待发消息
└── deploy/
    └── wechat-codebuddy.service   # systemd unit（可选）
```

★ 是关键文件。

---

## 6. 微信接入协议（iLink）

本网关用微信官方 **iLink 协议**（`https://ilinkai.weixin.qq.com`），和 ClawBot 同源。

### 6.1 收消息

`POST /ilink/bot/getupdates`

```json
{"get_updates_buf": "<游标>", "base_info": {"channel_version": "2.2.0"}}
```

- 服务端长轮询约 35 秒，客户端超时用 **50 秒**
- 入站文本在 `msgs[].item_list[].text_item.text`
- 带 `context_token` 时回复必须原样放回
- 入站图片/视频/文件下载解密到 `state/media/<user_id>/`，路径拼进交给 WorkBuddy 的文本

### 6.2 发消息

```json
{
  "msg": {
    "from_user_id": "",
    "to_user_id": "<入站 from_user_id>",
    "client_id": "<每次新的 uuid4>",
    "message_type": 2,
    "message_state": 2,
    "item_list": [{"type": 1, "text_item": {"text": "内容"}}],
    "context_token": "<有则必带>"
  },
  "base_info": {"channel_version": "2.2.0"}
}
```

- `client_id` 不要用空字符串
- 超长文本按顺序切块，块间间隔 1.5 秒
- 发送时每 2 秒调 `sendtyping`（`status=1`），微信显示「正在输入」；发完 `status=2` 关掉

### 6.3 请求头

```python
{
    "Content-Type": "application/json",
    "AuthorizationType": "ilink_bot_token",
    "Authorization": f"Bearer {token}",
    "X-WECHAT-UIN": "<base64(uin)>",
    "iLink-App-Id": "bot",
    "iLink-App-ClientVersion": str((2 << 16) | (2 << 8) | 0),  # 131584
}
```

### 6.4 错误处理

- `ret`/`errcode` = 0：成功
- `-2`：先退避（可能是会话未就绪，区分处理）
- `-14`：会话失效，**不要重试**，慢轮询（60 秒）等用户重新发消息或重新扫码
- 其他非 0：记 errmsg，停 5 秒再轮询

### 6.5 context_token（关键）

**bot 主动发消息必须带 `context_token`，而这个 token 只能从「用户先给 bot 发的消息」里获取。**

扫码绑定不产生 token → 无 token 的发送 API 返回 `ret=0` 但**静默丢弃**（用户收不到）。

所以流程设计成：绑定后**缓存登录链接** → 等用户回任意消息（此时有 token）→ 带 token 发链接（必达）。

---

## 7. 扫码绑定（wxpair）

逆向自 `openilink-sdk-php`（GitHub: `openilink/openilink-sdk-php`）：

- `GET /ilink/bot/get_bot_qrcode?bot_type=3` → `{qrcode, qrcode_img_content, ret}`
- `GET /ilink/bot/get_qrcode_status?qrcode=<key>` → 状态机 `wait/scaned/expired/confirmed`
- `confirmed` 返回 `bot_token`/`ilink_bot_id`/`baseurl`/`user_id`

绑定成功后自动：
- 写 `WEIXIN_TOKEN`/`WEIXIN_ACCOUNT_ID` 到 `state/.env`
- 把扫码人 `user_id` 加进 `state/pairing/weixin-approved.json`（白名单）
- 写 `state/wxpair/bind_result.json`

二维码过期自动刷新（最多 5 次），整体超时 8 分钟。

---

## 8. WorkBuddy 登录（wblogin）

CodeBuddy CLI 登录是 **URL 回调型，不是二维码**：

1. pty 起 codebuddy → 等 trust 界面（12s）+ 连发 3 次 `\r` 过 trust
2. 抓登录链接（去换行匹配 `https://copilot.tencent.com/login?platform=CLI&state=...`）
3. **CLI 进程绝不能退出**（否则回调找不到原进程、凭据不落盘）
4. 轮询 `~/.local/share/CodeBuddyExtension/Data/Public/auth/` 等凭据落盘
5. 凭据文件：`Tencent-Cloud.coding-copilot.info`

实现见 `wblogin.py`（`flow`/`status`/`url`/`check` 四个子命令）。

---

## 9. 媒体收发

- **入站**：图片/视频/文件/语音下载解密到 `state/media/<user_id>/`，路径拼进文本交给 WorkBuddy
- **出站**：回复里单独一行 `[send-media] 文件的绝对路径`，网关先发文字正文再发媒体
- **加解密**：AES-128-ECB，优先用 `cryptography`，缺失回退纯 Python 实现
- 出站条目结构：`file_item`（图片 `image_item`），`media` 只放 `encrypt_query_param`/`aes_key`/`encrypt_type`（固定 `1`），不要塞文件名

---

## 10. 长期运行

**cron 看守**（推荐）：

```bash
crontab -e
# 加一行：
*/5 * * * * /bin/bash $HOME/apps/wechat-codebuddy/monitor.sh
```

`monitor.sh` 每 5 分钟检查 `main.py`，没有就拉起（不停 worker）。

**systemd**（有 systemd 的环境）：见 `deploy/wechat-codebuddy.service`。

---

## 11. 已知风险

- **context_token 24h 过期**：用户长时间不发消息，token 失效，bot 无法主动推消息（需用户再发一条建立）
- **-14 会话失效**：用户重新发消息或重新扫码才能恢复
- **同一时间只跑一个 WorkBuddy**：新消息排队，不并行
- **消息先入 pending 再推进游标**：同一条不会因游标重放再开一条
- **微信绑定会过期**：token 失效需重新扫码（`/wxpair` 或重跑 `run.sh`）

---

## 12. 常见问题

**Q：扫码后没收到登录链接？**  
A：绑定成功那一刻没有 context_token，bot 发的提示会静默丢失。你只要**给 bot 回任意消息**（如「登录」），worker 就自动把链接带 token 发给你（必达）。

**Q：WorkBuddy 已登录但微信绑定丢了？**  
A：WorkBuddy 凭据持久（`~/.local/share/CodeBuddyExtension/Data/Public/auth/`），重跑 `run.sh` 只需重新扫微信码，**不用再点登录链接**。

**Q：绑定超时把之前的成功绑定清了？**  
A：已修。`wxpair.py` 的 `_write_result` 守卫，失败结果不再覆盖成功绑定。

**Q：Android 下 `sh run.sh` 报错？**  
A：用 `bash run.sh`（dash 不支持 `set -o pipefail`，已改 `set -eu` 兼容）。

**Q：装依赖慢？**  
A：`install.sh` 自动切国内镜像（npm → npmmirror，pip → 清华源）。

---

## 13. 致谢 / 参考

- 微信 iLink 协议逆向：[openilink/openilink-sdk-php](https://github.com/openilink/openilink-sdk-php)
- ClawBot/OpenClaw 机制参考：[x-cmd weixin 模块](https://cn.x-cmd.com/blog/260327/)
- WorkBuddy 后端：[腾讯 CodeBuddy CLI](https://copilot.tencent.com/)

---

## License

MIT

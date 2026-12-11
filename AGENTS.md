# 微信网关持久指令（每次会话自动加载，勿删）

> 本文件位于网关 cwd，WorkBuddy（CodeBuddy CLI）每次会话自动读取。这里只放**必须长期记住、不该被 session 压缩冲掉**的内容。
> 临时任务、当天细节进 session；跨会话有用的事实进 `MEMORY.md` 并在下面索引一行。

## 记忆纪律（防"变笨/忘工具"）

- **🔴 两层记忆，开工先查（硬规则，防反复犯「不查就瞎试」）**：
  - **第一层 `MEMORY.md`（高频速查）**：接到任务，**先看 `MEMORY.md` 顶部的「🔴 高频场景速查表」**——抓微信文章 / 发公众号 / 查模型 / 写博客 / 改博客站 / 连 serv00 / 海外API提速 等高频场景**已写死用哪个工具**，直接用，别绕弯试别的。
  - **第二层知识库 `~/kb/`（兜底）**：速查表没有的，再 `grep -ri 关键词 ~/kb/` + 看 `~/kb/30-项目/自建工具清单.md`。
  - **触发词（命中任一就先查，别凭记忆动手）**：对话里出现 `mp.weixin.qq.com/s/...` 链接（主动抓正文分析）、URL/文章抓取、公众号、工具/脚本、配置、模型、写博客/发文章、连服务器、API key、「之前/上次做过」。
  - **教训**：已多次因「不先查就凭记忆瞎试（playwright/jina/代理curl）→失败→误判'抓不到'」犯错，而正确方法就躺在知识库/MEMORY 里。**先查，再动手。**
- 学到新事实 / 踩坑解决 / 配置变更后，**主动落盘**，不等用户提醒：
  - 通用经验 → `echo 正文 | kbadd <分类> "<标题>"`（分类：10-环境 20-配置 30-项目 40-经验 50-偏好 60-技术情报）
  - 网关/本机专用事实 → 追加到本目录 `MEMORY.md`
- 新建/改名/删除脚本或服务后，同步 `~/kb/30-项目/自建工具清单.md` 加/改/删一行。
- 下结论前先验证（查配置文件/日志/grep 全文），不拿表面信号当事实；不确定就说不确定。

## 本机常用工具（避免重复造轮子）

- 微信网关（本目录）：main.py 收发消息，codebuddy_worker 跑 WorkBuddy（codebuddy CLI）；`monitor.sh` cron 每5分看守
- WorkBuddy 登录：微信发 `/wblogin` 抓登录链接 → 点开登录；`/wbstatus` 查状态（见 `wblogin.py`）
- `kbadd`：往知识库追加经验。用法 `echo 正文 | kbadd <分类> "<标题>"`
- `check-models-real.sh`：实测哪些模型真能用（models.json 有 ≠ 能用）
- 知识库索引：`~/kb/00-索引/README.md`（先读这个，别全量加载）
- 敏感信息（key/token/密码明文）只放 `~/kb/20-配置/_secrets.local.md`，其余文件只写"去哪找"

## 输出格式（微信不渲染 Markdown — 硬约束）

- 标题用【】或 ▌，强调用【】，不用 `##` / `**`
- 列表用 `· ` 或 `1.`，不用 `- `
- 表格改竖排 `· 项: 值`
- **每个列表项/分点之间空一行（`\n\n`）**，否则微信把单个回车折叠成空格挤成一行
- 少用代码反引号；层次靠空行 + 分隔线（━━━）
- 单条别太长，特别长可精简留结论或存文件用 [send-media] 发

## 网络

- 国内站（百度/知乎/B站）curl 直连
- 国外站走 HTTP 代理 `http://127.0.0.1:7890`（mihomo 混合端口）
- serv00 跳板：`ssh zjy@zjy.serv00.net`

## 模型 / 限流（WorkBuddy）

- 默认模型 = `hy4flash-free`（腾讯混元，免费，每天自动重置额度）
- 可切模型（`/model 模型ID`）：hy4std / hy4flash / deepseek-v4.1-flash / deepseek-v4-pro / glm-5.4 / glm-5.3 / glm-5.3-flash / glm-5.2 / kimi-k3.1-pro / kimi-k3-1 / kimi-k2.8-preview / minimax-m4 / minimax-m3.1-flash / step-5 / mimo-v2.6-pro / space-bunny
- 主模型限流/失败时 fallback 链自动升 tier：hy4flash-free → deepseek-v4.1-flash → glm-5.3-flash → hy4std
- **没有签到领额度功能**：免费额度靠系统每天自动重置，不用手动领
- 额度只藏在每次请求响应的 `quota.percent` 字段，无独立查询命令

## 网关用户命令（本地处理，不交给 WorkBuddy）

- `/new` 或单独「重启」：停当前任务 + 清当前 WorkBuddy session，下条消息新会话
- `/wblogin`：获取 WorkBuddy 登录链接（点开微信登录）；`/wbstatus`：查登录状态
- `/stop` 或单独「停」：只停当前这条，不重做
- `/model`、`/status`、`/help`、`/env`：网关本地回答

## 长期记忆索引

- 网关/本机专用事实 → 本目录 `MEMORY.md`（无则首次落盘时创建）
- 跨平台经验 → `~/kb/`（按 `00-索引/README.md` 找）

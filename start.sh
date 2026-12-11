#!/usr/bin/env bash
# 微信-WorkBuddy 网关 一键启动
# 新用户：bash start.sh  → 终端出二维码 → 微信扫码 → 微信自动收到 WorkBuddy 登录链接 → 点链接登录 → 聊天
# 已绑定：bash start.sh  → 直接启动网关
# Ctrl+C 停止整个流程。
set -eu

# 支持 curl | bash：若 stdin 是管道，则克隆到固定目录
if [ ! -t 0 ]; then
    FIXED_DIR="$HOME/apps/wechat-workbuddy-gateway"
    echo "🔄 检测到管道模式，克隆项目到 $FIXED_DIR …"
    mkdir -p "$FIXED_DIR"
    cd "$FIXED_DIR"
    if [ ! -d .git ]; then
        git clone --depth=1 https://github.com/zaojingyoutu/wechat-workbuddy-gateway.git .
    fi
    if [ -f start.sh ]; then
        PROJECT="$FIXED_DIR"
    elif [ -f wechat-workbuddy-gateway/start.sh ]; then
        PROJECT="$FIXED_DIR/wechat-workbuddy-gateway"
        cd "$PROJECT"
    else
        echo "❌ 克隆后找不到 start.sh" >&2; exit 1
    fi
else
    cd "$(dirname "$0")"
    PROJECT="$(pwd)"
fi

# 终端颜色（非 tty 自动失效）
if [ -t 1 ]; then
    G=$'\033[32m'; Y=$'\033[33m'; C=$'\033[36m'; B=$'\033[1m'; R=$'\033[0m'
else
    G=""; Y=""; C=""; B=""; R=""
fi

banner() {
    echo "${C}${B}"
    cat <<'BANNER'
  ┌─────────────────────────────────────┐
  │   微信 · WorkBuddy 网关              │
  │   微信扫码绑定 → WorkBuddy 后端对话   │
  └─────────────────────────────────────┘
BANNER
    echo "${R}"
}

banner

# ── 0. 依赖自检（缺就提示装）─────────────────────────
if ! python3 -c "import qrcode" 2>/dev/null; then
    echo "${Y}⚠️  缺 qrcode 依赖，先装：${R}"
    echo "    python3 -m pip install qrcode"
    echo "    （或重跑 bash install.sh）"
    exit 1
fi
if [ ! -f ~/.local/share/CodeBuddyExtension/Data/Public/auth/Tencent-Cloud.coding-copilot.info ] 2>/dev/null; then
    echo "${Y}ℹ️  WorkBuddy 还没登录（不影响，绑完后登录链接会自动推到你微信）${R}"
fi

# ── 1. 看是否已绑定 ────────────────────────────────
BOUND="$(python3 wxpair.py check 2>/dev/null || echo no)"

if [ "$BOUND" = "yes" ]; then
    echo "${G}✅ 微信已绑定，直接启动网关…${R}"
    echo "${C}   （微信里给 bot 发消息即可对话；发 /wblogin 可重登 WorkBuddy）${R}"
    echo ""
    exec python3 -u main.py
fi

# ── 2. 未绑定：跑 daemon 一键流程 ───────────────────
echo "${B}未检测到微信绑定。开始一键绑定流程：${R}"
echo "${C}  · 终端会显示二维码（也可打开 state/wxpair/qrcode.png 扫）${R}"
echo "${C}  · 用要绑定的微信扫码 → 点「确认绑定」${R}"
echo "${C}  · 绑定后我自动给你微信发 WorkBuddy 登录引导${R}"
echo ""
echo "${Y}按 Ctrl+C 可随时中止${R}"
echo "────────────────────────────────────────"

exec python3 -u wxpair.py daemon

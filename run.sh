#!/usr/bin/env bash
# 微信-WorkBuddy 网关：一条命令全搞定
# 首次：自动装依赖 → 生成二维码 → 扫码 → 自动发登录引导 → 起网关
# 之后：直接起网关 / 未绑定则走绑定流程
# 用法：bash run.sh  或  bash <(curl -fsSL https://.../run.sh)
set -eu

# 支持 curl | bash：若 stdin 是管道，则克隆到固定目录
if [ ! -t 0 ]; then
    # 管道模式：下载完整仓库到固定位置
    FIXED_DIR="$HOME/apps/wechat-workbuddy-gateway"
    echo "🔄 检测到管道模式，克隆项目到 $FIXED_DIR …"
    mkdir -p "$FIXED_DIR"
    cd "$FIXED_DIR"
    if [ ! -d .git ]; then
        git clone --depth=1 https://github.com/zaojingyoutu/wechat-workbuddy-gateway.git .
    fi
    # 找到 run.sh 所在目录（可能是子目录）
    if [ -f run.sh ]; then
        PROJECT="$FIXED_DIR"
    elif [ -f wechat-workbuddy-gateway/run.sh ]; then
        PROJECT="$FIXED_DIR/wechat-workbuddy-gateway"
        cd "$PROJECT"
    else
        echo "❌ 克隆后找不到 run.sh" >&2; exit 1
    fi
else
    # 正常文件模式
    cd "$(dirname "$0")"
    PROJECT="$(pwd)"
fi

# 颜色
if [ -t 1 ]; then
    G=$'\033[32m'; Y=$'\033[33m'; C=$'\033[36m'; B=$'\033[1m'; R=$'\033[0m'
else G=""; Y=""; C=""; B=""; R=""; fi

banner() {
    echo "${C}${B}"
    cat <<'BANNER'
  ┌─────────────────────────────────────┐
  │   微信 · WorkBuddy 网关              │
  │   一条命令：安装 → 绑定 → 登录 → 聊天   │
  └─────────────────────────────────────┘
BANNER
    echo "${R}"
}

banner

# ── 0. 快速自检：已装好就跳过 install ───────────────
need_install=0
# Node + CodeBuddy CLI
if ! command -v codebuddy >/dev/null 2>&1; then
    echo "${Y}⚠️  未检测到 codebuddy 命令，需安装${R}"
    need_install=1
fi
# Python deps
if ! python3 -c "import qrcode, cryptography" 2>/dev/null; then
    echo "${Y}⚠️  Python 依赖缺失，需安装${R}"
    need_install=1
fi

if [ $need_install -eq 1 ]; then
    echo "${C}🔧 首次运行，自动安装依赖（约 1-2 分钟）…${R}"
    echo "${Y}   含：Node/CodeBuddy CLI (~408MB) + Python qrcode/cryptography${R}"
    bash install.sh
    echo "${G}✅ 安装完成${R}"
    echo ""
else
    echo "${G}✅ 依赖已就绪，跳过安装${R}"
    echo ""
fi

# ── 1. 判断绑定状态 → 走 start.sh 逻辑 ─────────────
BOUND="$(python3 wxpair.py check 2>/dev/null || echo no)"

if [ "$BOUND" = "yes" ]; then
    echo "${G}✅ 微信已绑定，直接启动网关…${R}"
    echo "${C}   （微信里给 bot 发消息即可对话；绑定时登录链接会自动推到微信，发 /wblogin 可重登）${R}"
    echo ""
    exec python3 -u main.py
fi

# ── 2. 未绑定：一键绑定+起网关 ──────────────────────
echo "${B}未检测到微信绑定。开始一键绑定流程：${R}"
echo "${C}  · 终端会显示二维码（也可打开 state/wxpair/qrcode.png 扫）${R}"
echo "${C}  · 用要绑定的微信扫码 → 点「确认绑定」${R}"
echo "${C}  · 绑定后我自动给你微信发 WorkBuddy 登录引导${R}"
echo ""
echo "${Y}按 Ctrl+C 可随时中止${R}"
echo "────────────────────────────────────────"

exec python3 -u wxpair.py daemon
#!/usr/bin/env bash
# 微信-CodeBuddy 网关 一键安装脚本
# 项目：~/apps/wechat-codebuddy
# 作用：装 CodeBuddy CLI（WorkBuddy 后端）+ Python 依赖 + 初始化 state/.env
# 说明：微信接入（二维码配对）由网关 main.py 复用原微信网关机制，本脚本只准备后端和依赖。

set -eu
cd "$(dirname "$0")"
PROJECT_DIR="$(pwd)"

echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo " 微信-CodeBuddy 网关 安装"
echo " 项目目录：$PROJECT_DIR"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

# ── 1. 检查平台 ────────────────────────────────────────────────
ARCH="$(uname -m)"
OS="$(uname -s)"
echo ""
echo "[1/6] 检查平台：$OS $ARCH"
if [ "$OS" != "Linux" ]; then
    echo "⚠️  本脚本针对 Linux（含 Android AidLux chroot）。其它系统请手动装依赖。"
fi

# ── 2. 检查 Node（CodeBuddy 要求 >= 18.20）──────────────────────
echo ""
echo "[2/6] 检查 Node.js"
NODE_OK=""
for c in node /usr/local/bin/node "$HOME/.local/share/pi-node/current/bin/node"; do
    if command -v "$c" >/dev/null 2>&1 || [ -x "$c" ]; then
        VER="$("$c" -v 2>/dev/null | sed 's/^v//')"
        MAJOR="${VER%%.*}"
        if [ -n "$VER" ] && [ "$MAJOR" -ge 18 ] 2>/dev/null; then
            echo "  ✅ Node $VER ($c)"
            NODE_OK="$c"
            break
        fi
    fi
done
if [ -z "$NODE_OK" ]; then
    echo "  ❌ 没找到 Node >= 18.20。CodeBuddy CLI 依赖它。"
    echo "     请先装 Node 18+，再重跑本脚本。"
    exit 1
fi

# ── 3. 装 CodeBuddy CLI（WorkBuddy 后端引擎）──────────────────
echo ""
echo "[3/6] 安装 CodeBuddy CLI（腾讯 WorkBuddy 同引擎）"
if command -v codebuddy >/dev/null 2>&1; then
    echo "  ✅ codebuddy 已安装：$(codebuddy --version 2>/dev/null | head -1)"
else
    echo "  ⏳ npm 全局安装 @tencent-ai/codebuddy-code ..."
    echo "     提示：未压缩 278MB / 装后约 408MB，aarch64 兼容正常。"
    # 国内加速：检测 npm registry 是否为官方源，是则切镜像
    REG="$(npm config get registry 2>/dev/null || echo https://registry.npmjs.org/)"
    if [ "$REG" = "https://registry.npmjs.org/" ]; then
        echo "     🔧 检测到官方源，临时切 npmmirror 加速…"
        npm install -g @tencent-ai/codebuddy-code --registry=https://registry.npmmirror.com
    else
        npm install -g @tencent-ai/codebuddy-code
    fi
    if command -v codebuddy >/dev/null 2>&1; then
        echo "  ✅ 安装完成：$(command -v codebuddy)"
    else
        echo "  ❌ 安装失败。检查 npm 源和网络后重试。"
        exit 1
    fi
fi

# ── 4. 装 Python 依赖 ─────────────────────────────────────────
echo ""
echo "[4/6] 安装 Python 依赖"
if [ -f requirements.txt ]; then
    # 国内加速：用清华源
    pip3 install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple 2>/dev/null || \
    pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple 2>/dev/null || \
    pip3 install -r requirements.txt 2>/dev/null || pip install -r requirements.txt
    # PEP 668 系统（Python 3.11+ / Debian 12+ / Ubuntu 23.04+）禁止全局 pip，需加参数
    if ! python3 -c "import cryptography, qrcode" 2>/dev/null; then
        echo "  ℹ️  检测到 PEP 668 限制或依赖未装齐，改用 --break-system-packages 重试…"
        pip3 install --break-system-packages -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple 2>/dev/null || \
        pip install --break-system-packages -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple 2>/dev/null || \
        pip3 install --break-system-packages -r requirements.txt 2>/dev/null || \
        pip install --break-system-packages -r requirements.txt
    fi
    if python3 -c "import cryptography, qrcode" 2>/dev/null; then
        echo "  ✅ Python 依赖已装"
    else
        echo "  ⚠️  Python 依赖没装齐（cryptography/qrcode 缺失）。网关仍可运行：cryptography 有内置纯 Python 回退，qrcode 仅在 /wxpair 扫码绑定需要。"
    fi
else
    echo "  ⚠️  没有 requirements.txt，跳过"
fi

# ── 5. 微信接入凭证（iLink bot 扫码绑定）──
echo ""
echo "[5/6] 微信接入凭证（微信 ClawBot / iLink）"
# 凭证由扫码绑定自动拿到。两种方式：
#   A. 网关跑起来后，在微信里发 /wxpair（生成二维码发到微信，扫了自动填 .env）
#   B. 终端直接跑：python3 wxpair.py pair
# 本脚本只检查凭证是否已填，没有则给引导。
has_wx=1
for key in WEIXIN_TOKEN WEIXIN_BASE_URL WEIXIN_ACCOUNT_ID; do
    val="$(grep -E "^$key=" state/.env 2>/dev/null | head -1 | cut -d= -f2- | tr -d "'\"")"
    if [ -z "$val" ]; then has_wx=0; fi
done
if [ "$has_wx" = "1" ]; then
    echo "  ✅ 微信凭证已配置（state/.env）"
else
    echo "  ⚠️  微信凭证还没填。用扫码绑定自动拿（推荐）："
    echo ""
    echo "     方式 A（推荐，绑定后自动填配置）："
    echo "       终端跑：python3 $PROJECT_DIR/wxpair.py pair"
    echo "       → 终端显示二维码 + 存 state/wxpair/qrcode.png"
    echo "       → 用要关联的微信扫 → 确认绑定 → 自动把 WEIXIN_TOKEN/ACCOUNT_ID 写进 state/.env"
    echo ""
    echo "     方式 B（网关已跑起来时）："
    echo "       在微信里发 /wxpair → 二维码发到微信 → 扫码 → 发 /wxpairstatus 查结果"
    echo ""
    echo "     已有旧网关凭证也可直接复制到 state/.env（一般用不到，扫码绑定会自动填）"
    echo ""
    if [ -f state/.env ]; then
        echo "     （state/.env 已存在，可扫码绑定覆盖，或手动补全三个 key）"
    else
        mkdir -p state
        echo "     已生成 state/.env 模板："
        cat > state/.env <<'ENV'
# 微信 ClawBot(iLink) 凭证 —— 由 /wxpair 或 wxpair.py pair 扫码绑定后自动填入
WEIXIN_TOKEN=
WEIXIN_BASE_URL=
WEIXIN_ACCOUNT_ID=
WEIXIN_HOME_CHANNEL=
WEIXIN_ALLOW_ALL_USERS=
WEIXIN_ALLOWED_USERS=
WEIXIN_DM_POLICY=

# WorkBuddy 后端（可选，留空用默认 hy4flash-free）
# WPI_PI_MODEL=hy4flash-free
ENV
    fi
fi

# ── 6. 检查 WorkBuddy 登录状态 ────────────────────────────────
echo ""
echo "[6/6] 检查 WorkBuddy 登录状态"
AUTH_DIR="$HOME/.local/share/CodeBuddyExtension/Data/Public/auth"
if [ -d "$AUTH_DIR" ] && [ -n "$(ls -A "$AUTH_DIR" 2>/dev/null)" ]; then
    echo "  ✅ WorkBuddy 已登录（凭据已落盘）"
else
    echo "  ℹ️  WorkBuddy 还没登录。不用管，跑 run.sh 扫码绑定后登录链接会自动推到你微信。"
fi

echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo " 安装完成！"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo ""
echo " 启动网关："
echo "   python3 $PROJECT_DIR/main.py"
echo ""
echo " 【完整使用流程】"
echo ""
echo " 1. 关联微信（扫码绑定，生成二维码发到你微信）："
    echo "    终端：python3 $PROJECT_DIR/wxpair.py pair"
    echo "    或 网关跑起来后在微信里发 /wxpair"
    echo "    → 扫二维码 → 确认绑定 → token 自动写进 state/.env"
    echo ""
    echo " 2. 启动网关（未绑定会自动出二维码，绑定后登录链接自动推到微信）："
    echo "    bash $PROJECT_DIR/run.sh"
    echo ""
    echo " 3. 终端扫码绑定 → 微信收到 WorkBuddy 登录链接 → 点开登录"
    echo "    （备用：微信里发 /wblogin 可重新获取登录链接）"
    echo ""
    echo " 4. 日常命令："
    echo "    /wbstatus     查看 WorkBuddy 登录状态"
    echo "    /wxpair       重新生成微信绑定二维码"
    echo "    /wxpairstatus 查微信绑定结果"
    echo "    /model        查看/切换模型"
    echo "    /help         全部命令"
    echo ""

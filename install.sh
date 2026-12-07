#!/usr/bin/env bash
# labmon 命令行一键安装脚本（macOS / Linux / WSL2）
# 复用仓库唯一的 dist.bootstrap_install（dist.wheel + dist.install_wheel + dist.upsert_client_toml）。
# 用法：
#   curl -fsSL https://raw.githubusercontent.com/SmallSpider0/labmon-open/main/install.sh | bash -s -- --url <看板地址> [--ca-file <路径>] [--public-url <地址>] [--repo <git地址>]
set -euo pipefail

DEFAULT_REPO="https://github.com/SmallSpider0/labmon-open.git"

REPO="$DEFAULT_REPO"
BOARD_URL=""
PUBLIC_URL=""
CA_FILE=""

usage() {
  cat <<'EOF'
用法：
  install.sh [--url <看板地址>] [--ca-file <内网CA公钥路径>] [--public-url <公网看板地址>] [--repo <仓库地址>]

选项：
  --url <URL>         写入或增量更新 ~/.config/labmon/client.toml 的看板根地址（支持 http/https）
  --ca-file <PATH>    内网自签 HTTPS 看板的 CA 公钥证书（PEM 格式，不含私钥），配合 --url 使用
  --public-url <URL>  可选：同时写入公网看板根地址作为备用入口
  --repo <GIT_URL>    覆盖安装源 Git 仓库地址（默认 https://github.com/SmallSpider0/labmon-open.git）
  -h, --help          显示此帮助
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --url)
      [ "$#" -ge 2 ] || { echo "[labmon] --url 需要一个参数" >&2; exit 2; }
      BOARD_URL="$2"
      shift 2
      ;;
    --url=*)
      BOARD_URL="${1#*=}"
      shift
      ;;
    --ca-file)
      [ "$#" -ge 2 ] || { echo "[labmon] --ca-file 需要一个参数" >&2; exit 2; }
      CA_FILE="$2"
      shift 2
      ;;
    --ca-file=*)
      CA_FILE="${1#*=}"
      shift
      ;;
    --public-url)
      [ "$#" -ge 2 ] || { echo "[labmon] --public-url 需要一个参数" >&2; exit 2; }
      PUBLIC_URL="$2"
      shift 2
      ;;
    --public-url=*)
      PUBLIC_URL="${1#*=}"
      shift
      ;;
    --repo)
      [ "$#" -ge 2 ] || { echo "[labmon] --repo 需要一个参数" >&2; exit 2; }
      REPO="$2"
      shift 2
      ;;
    --repo=*)
      REPO="${1#*=}"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "[labmon] 未知参数：$1（运行 --help 查看用法）" >&2
      exit 2
      ;;
  esac
done

find_python() {
  local cand
  for cand in "${PYTHON:-}" python3.14 python3.13 python3.12 python3.11 python3; do
    [ -n "$cand" ] || continue
    if command -v "$cand" >/dev/null 2>&1; then
      if "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
        echo "$cand"
        return 0
      fi
    fi
  done
  return 1
}

PY="$(find_python || true)"
if [ -z "$PY" ]; then
  echo "[labmon] 需要 Python 3.11 或更新版本。可用 PYTHON=/路径/python3 指定后重试。" >&2
  exit 1
fi

if ! command -v git >/dev/null 2>&1; then
  echo "[labmon] 未检测到 git。请先安装 git，或在看板「我的 → 账号与安装 → 无 GitHub / 离线环境备用」下载离线安装脚本。" >&2
  exit 1
fi

if ! "$PY" -Ic 'import venv, ensurepip' 2>/dev/null; then
  PY_VER="$("$PY" -Ic 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || echo "3")"
  echo "[labmon] 当前 Python（${PY}，版本 ${PY_VER}）缺少 venv/ensurepip 组件，无法创建独立虚拟环境。" >&2
  echo "[labmon] 请按系统安装后重试：" >&2
  echo "  - Debian / Ubuntu：sudo apt update && sudo apt install -y python${PY_VER}-venv（或 python3-venv）" >&2
  echo "  - Fedora / RHEL：  sudo dnf install -y python3-pip" >&2
  echo "  - macOS：          brew install python@3.12" >&2
  echo "[labmon] 或使用 PYTHON=/路径/python3 指定已带完整 venv 的 Python 重试。" >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
SRC_DIR="$TMP_DIR/repo"
ARGS_JSON="$TMP_DIR/args.json"
FIXED_OUT="$TMP_DIR/fixed_bin"

echo "[labmon] 拉取仓库（${REPO}）..."
git clone --depth 1 --branch main "$REPO" "$SRC_DIR"
COMMIT="$(git -C "$SRC_DIR" rev-parse HEAD)"

echo "[labmon] 通过 dist.bootstrap_install 安装到独立虚拟环境（提交 ${COMMIT:0:7}）..."
# 在切换目录到临时仓库前，先基于调用者原始工作目录把相对 --ca-file 解析为绝对路径
"$PY" -c '
import json, sys
from pathlib import Path
ca = sys.argv[5].strip()
if ca:
    ca = str(Path(ca).expanduser().resolve())
Path(sys.argv[1]).write_text(json.dumps({
    "commit": sys.argv[2],
    "url": sys.argv[3],
    "public_url": sys.argv[4],
    "ca_file": ca,
    "fixed_out": sys.argv[6],
    "source": "install.sh",
}), encoding="utf-8")
' "$ARGS_JSON" "$COMMIT" "$BOARD_URL" "$PUBLIC_URL" "$CA_FILE" "$FIXED_OUT"

(cd "$SRC_DIR" && "$PY" -m labmon.dist --bootstrap-json "$ARGS_JSON")

LABMON_BIN="$(cat "$FIXED_OUT")"
"$LABMON_BIN" skill sync
"$LABMON_BIN" --version

BIN_DIR="$HOME/.local/bin"
NEED_PATH_FIX=0
case ":${PATH:-}:" in
  *":$BIN_DIR:"*) ;;
  *)
    NEED_PATH_FIX=1
    RC_FILE="\$HOME/.profile"
    case "${SHELL:-}" in
      */zsh) RC_FILE="\$HOME/.zshrc" ;;
      */bash) RC_FILE="\$HOME/.bashrc" ;;
    esac
    echo "[labmon] 提示：${BIN_DIR} 当前不在 PATH 中。可复制下面一行写入 shell 配置并立即生效："
    echo "  echo 'export PATH=\"\$HOME/.local/bin:\$PATH\"' >> ${RC_FILE} && source ${RC_FILE}"
    ;;
esac

echo "[labmon] 如后续新装 AI 客户端（Claude Code / Codex / Gemini / Cursor），运行 labmon skill sync 即可同步 skill。"
if [ "$NEED_PATH_FIX" -eq 1 ]; then
  echo "[labmon] 安装完成。下一步可先用绝对路径直接登录：~/.local/bin/labmon login（配置 PATH 后即可直接运行 labmon login）"
else
  echo "[labmon] 安装完成。下一步请在终端手动运行：labmon login"
fi

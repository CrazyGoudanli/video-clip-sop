#!/bin/zsh
# 本机转写(免费、不上传)。
# 用法: transcribe.sh <输入文件夹(含 mp4/mov/m4v,可以是链接)> <输出文件夹>
# 产物: <输出>/audio/*.m4a、<输出>/transcript/*.{json,srt,txt,...}
# 配置.json 可选: 转写模型 / 转写模型本地路径 / 转写模型镜像(如 https://hf-mirror.com)
set -e
export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"
ROOT="${0:A:h}/../.."
SRC="$1"; OUT="$2"
[ -d "$SRC" ] || { echo "输入文件夹不存在: $SRC"; exit 2; }
[ -n "$OUT" ] || { echo "缺少输出文件夹"; exit 2; }
mkdir -p "$OUT/audio" "$OUT/transcript"
ROOT="$(cd "${0:A:h}/../.." && pwd)"
# 禁用 hf-xet(XetHub CAS 客户端在弱网/代理下容易报 CAS Client Error 卡死),改走稳定 HTTPS 断点续传
export HF_HUB_DISABLE_XET=1

MODEL="$(python3 -I -c "import json,os;from pathlib import Path;p=Path('$ROOT/配置.json');c=json.load(open(p)) if p.exists() else {};print(c.get('转写模型') or 'mlx-community/whisper-large-v3-turbo')")"
LOCAL="$(python3 -I -c "import json,os;from pathlib import Path;p=Path('$ROOT/配置.json');c=json.load(open(p)) if p.exists() else {};print(os.path.expanduser(c.get('转写模型本地路径') or ''))")"
MIRROR="$(python3 -I -c "import json,os;from pathlib import Path;p=Path('$ROOT/配置.json');c=json.load(open(p)) if p.exists() else {};print((c.get('转写模型镜像') or '').rstrip('/'))")"

HF_CACHE="${HF_HUB_CACHE:-${HF_HOME:-$HOME/.cache/huggingface}/hub}"
SNAP_DIR="$HF_CACHE/models--${MODEL//\//--}/snapshots"

if [ -n "$LOCAL" ] && [ -e "$LOCAL" ]; then
  MODEL="$LOCAL"
  export HF_HUB_OFFLINE=1
  unset ALL_PROXY all_proxy HTTPS_PROXY https_proxy HTTP_PROXY http_proxy
  echo "[$(date +%T)] 使用本地转写模型: $MODEL"
elif [[ "$MODEL" != /* ]] && [ -d "$SNAP_DIR" ] && find -L "$SNAP_DIR" -type f \( -name "*.safetensors" -o -name "*.npz" \) -size +10M 2>/dev/null | grep -q .; then
  # 必须检测到真实权重文件(*.safetensors 或 *.npz)存在,才切离线模式,避免上次下载中断后误判离线
  export HF_HUB_OFFLINE=1
  unset ALL_PROXY all_proxy HTTPS_PROXY https_proxy HTTP_PROXY http_proxy
else
  if [ -n "$MIRROR" ]; then
    export HF_ENDPOINT="$MIRROR"
    echo "[$(date +%T)] 转写模型镜像: $HF_ENDPOINT"
  fi
  PROXY="$(python3 -I -c "import json;print(json.load(open('$ROOT/配置.json')).get('代理',''))" 2>/dev/null || true)"
  if [ -n "$PROXY" ]; then
    export HTTPS_PROXY="$PROXY" HTTP_PROXY="$PROXY" ALL_PROXY="$PROXY"
  elif [ -z "${HF_ENDPOINT:-}" ]; then
    # 未配代理时默认走国内可直连的 HF 镜像加速首次 1.6GB 模型下载
    export HF_ENDPOINT="https://hf-mirror.com"
  fi
fi

for f in "$SRC"/*.(mp4|MP4|mov|MOV|m4v|M4V)(N); do
  name="${f:t:r}"
  a="$OUT/audio/$name.m4a"
  [ -f "$a" ] || ffmpeg -nostdin -loglevel error -y -i "$f" -vn -ac 1 -ar 16000 -c:a aac -b:a 32k "$a"
  if [ ! -f "$OUT/transcript/$name.json" ]; then
    echo "[$(date +%T)] 转写 $name"
    set +e
    out="$(mlx_whisper "$a" --model "$MODEL" --language zh \
      --initial-prompt "以下是普通话的讲解，使用简体中文和标点。" \
      --condition-on-previous-text False \
      --output-format all --output-dir "$OUT/transcript" --output-name "$name" --verbose False 2>&1)"
    rc=$?
    set -e
    echo "$out"
    if [ $rc -ne 0 ] || [ ! -s "$OUT/transcript/$name.json" ]; then
      low="$(echo "$out" | tr '[:upper:]' '[:lower:]')"
      if echo "$low" | grep -Eq 'localentrynotfound|connecterror|huggingface|hf_hub|ssl|certificate|eof occurred|download|connection'; then
        echo "[$(date +%T)] 转写失败(模型下载失败):$name — 可在配置.json 设 转写模型镜像 或 转写模型本地路径 后重试"
      else
        echo "[$(date +%T)] 转写失败(识别失败):$name — 看上面 mlx_whisper 报错"
      fi
      exit 1
    fi
  fi
done
echo "[$(date +%T)] DONE"

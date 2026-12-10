#!/usr/bin/env bash
# 本地起后端：把 OSS CAD Suite 工具链与 venv 放进 PATH
# 环境变量名含中文，bash 不能直接 export，需借 env 转发
set -u
cd "$(dirname "$0")/../backend" || exit 1
export PATH="/home/node/oss-cad-suite/bin:/home/node/venv/bin:$PATH"
exec env "片从目录=/workspace" \
    uvicorn app.main:app --host "${SPISLAVE_HOST:-127.0.0.1}" --port "${SPISLAVE_PORT:-13030}"

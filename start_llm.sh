#!/usr/bin/env bash
set -euo pipefail

# Linux 下启动 llama-server（提供 OpenAI 兼容 /v1 接口）
# 可通过环境变量覆盖：MODEL_PATH / SERVER_BIN / HOST / PORT / NGL / CTX_SIZE / OPS_AGENT_LLM_MODEL

MODEL_PATH="${MODEL_PATH:-./models/Qwen3.5-9B-Q4_K_M.gguf}"
SERVER_BIN="${SERVER_BIN:-llama-server}"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8080}"
NGL="${NGL:-99}"
CTX_SIZE="${CTX_SIZE:-16384}"
# 模型别名默认 Qwen3.5-9B，可用 OPS_AGENT_LLM_MODEL 覆盖（与 config.toml 默认模型名保持一致）
ALIAS="${OPS_AGENT_LLM_MODEL:-Qwen3.5-9B}"

if ! command -v "${SERVER_BIN}" >/dev/null 2>&1 && [[ ! -x "${SERVER_BIN}" ]]; then
  echo "[错误] 未找到可执行的 llama-server：${SERVER_BIN}" >&2
  exit 1
fi

if [[ ! -f "${MODEL_PATH}" ]]; then
  echo "[错误] 未找到模型文件：${MODEL_PATH}" >&2
  exit 1
fi

echo "[信息] llama-server : ${SERVER_BIN}"
echo "[信息] 模型文件     : ${MODEL_PATH}"
echo "[信息] 监听地址     : http://${HOST}:${PORT}/v1"
echo "[信息] 上下文长度   : ${CTX_SIZE}，GPU 层数：${NGL}"
echo "[信息] 模型别名     : ${ALIAS}"

exec "${SERVER_BIN}" \
  --model "${MODEL_PATH}" \
  --host "${HOST}" \
  --port "${PORT}" \
  -ngl "${NGL}" \
  --ctx-size "${CTX_SIZE}" \
  --alias "${ALIAS}" \
  --jinja \
  "$@"

#!/usr/bin/env bash
# 启动 studay 评测环境（不修改 studay 代码）。
#
# 为什么需要代理：
#   studay 硬编码 LLM base_url=http://192.168.137.1:1234，实际请求 /chat/completions；
#   LM Studio 只在 /v1/chat/completions 提供接口。
#   这里启动 llm_path_proxy.py，并通过 HTTP_PROXY 注入到 studay 进程，
#   把路径重写后转发给 LM Studio。
#
# 用法：
#   bash scripts/start_studay_with_proxy.sh
# 停止：
#   kill $(cat /tmp/studay_server.pid) $(cat /tmp/llm_proxy.pid)
set -euo pipefail

AI_MODEL_DIR="/home/chushi/ai_studay/ai_model_v9"
STUDY_DIR="/home/chushi/ai_studay/studay"
PROXY_PORT="${PROXY_PORT:-1235}"
STUDY_PORT="${STUDY_PORT:-8000}"
LOG_DIR="$AI_MODEL_DIR/report_test_runner"
mkdir -p "$LOG_DIR"

# 1) LLM 路径重写代理
if ss -ltn 2>/dev/null | grep -q ":${PROXY_PORT} "; then
  echo "[start] llm_path_proxy 已在 :${PROXY_PORT} 监听"
else
  nohup python3 "$AI_MODEL_DIR/scripts/llm_path_proxy.py" --port "$PROXY_PORT" \
    >> "$LOG_DIR/llm_proxy.log" 2>&1 &
  echo $! > /tmp/llm_proxy.pid
  echo "[start] llm_path_proxy pid=$(cat /tmp/llm_proxy.pid)"
fi

# 2) studay（只运行，不写它的源码目录；PYTHONDONTWRITEBYTECODE 避免生成 pycache）
if ss -ltn 2>/dev/null | grep -q ":${STUDY_PORT} "; then
  echo "[start] studay 已在 :${STUDY_PORT} 监听"
else
  cd "$STUDY_DIR"
  HTTP_PROXY="http://127.0.0.1:${PROXY_PORT}" \
  http_proxy="http://127.0.0.1:${PROXY_PORT}" \
  HTTPS_PROXY="http://127.0.0.1:${PROXY_PORT}" \
  https_proxy="http://127.0.0.1:${PROXY_PORT}" \
  NO_PROXY="127.0.0.1,localhost,172.31.49.153" \
  no_proxy="127.0.0.1,localhost,172.31.49.153" \
  PYTHONDONTWRITEBYTECODE=1 \
  nohup python3 -m uvicorn main:app --host 0.0.0.0 --port "$STUDY_PORT" \
    > "$LOG_DIR/studay_server.log" 2>&1 &
  echo $! > /tmp/studay_server.pid
  echo "[start] studay pid=$(cat /tmp/studay_server.pid)"
fi

# 3) 就绪探活（import 时会重建 Milvus collection，需等待）
code=$(curl -s -o /dev/null -w '%{http_code}' \
  --retry 100 --retry-delay 5 --retry-all-errors --max-time 10 \
  "http://127.0.0.1:${STUDY_PORT}/" || true)
echo "[start] studay ready code=${code}"
if [ "$code" != "200" ]; then
  echo "[start] 启动未就绪，请检查 $LOG_DIR/studay_server.log" >&2
  exit 1
fi

echo "[start] 下一步：cd $AI_MODEL_DIR && python3 test_runner.py"

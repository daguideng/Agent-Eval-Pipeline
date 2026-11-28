# scripts/probe_agent.py
"""
开跑前 5 分钟探针：探活 → 认证冒烟 → 协议/用量可见性。
三个全绿再开跑，避免跑 3 小时才发现认证错。
"""
import json
import sys
import requests
from auth import build_headers
from config import (
    AGENT_BASE_URL, AGENT_HEALTH_PATH, AGENT_CHAT_PATH, AGENT_MODEL_NAME,
    AGENT_CONNECT_TIMEOUT, AGENT_READ_TIMEOUT, AGENT_PROTOCOL,
)


def main():
    base = AGENT_BASE_URL.rstrip("/")
    if not base:
        print("❌ AGENT_BASE_URL 未配置")
        return 1

    # 1) 探活
    try:
        r = requests.get(f"{base}{AGENT_HEALTH_PATH}", timeout=AGENT_CONNECT_TIMEOUT)
        print(f"✅ 健康检查: {r.status_code}")
        if r.status_code >= 400:
            return 1
    except Exception as e:
        print(f"❌ 健康检查失败: {e}")
        return 1

    # 2) 认证 + 协议冒烟
    if AGENT_PROTOCOL == "custom":
        payload = {"query": "ping", "session_id": "probe", "history": [], "dry_run": True}
    elif AGENT_PROTOCOL == "ollama":
        payload = {"model": AGENT_MODEL_NAME, "prompt": "ping", "stream": False}
    else:
        payload = {"model": AGENT_MODEL_NAME,
                   "messages": [{"role": "user", "content": "ping"}],
                   "temperature": 0.0}
    headers = build_headers(body=json.dumps(payload), trace_id="probe-001")
    try:
        r = requests.post(f"{base}{AGENT_CHAT_PATH}", headers=headers,
                          json=payload, timeout=(AGENT_CONNECT_TIMEOUT, AGENT_READ_TIMEOUT))
        print(f"✅ 冒烟: {r.status_code} | {r.elapsed.total_seconds():.2f}s")
        if r.status_code != 200:
            print(f"   响应: {r.text[:300]}")
            return 1
        data = r.json()
    except Exception as e:
        print(f"❌ 冒烟失败: {e}")
        return 1

    # 3) 协议/用量可见性
    if AGENT_PROTOCOL in ("openai", "openai_stream"):
        assert "choices" in data, f"响应体不是 OpenAI 格式: {list(data.keys())}"
        usage = data.get("usage") or {}
        print(f"✅ 用量: {usage or '缺失（将用 tiktoken 估算）'}")
    elif AGENT_PROTOCOL == "custom":
        assert "answer" in data, f"响应体缺 answer: {list(data.keys())}"
        print("✅ 自定义协议 answer 字段存在")
    elif AGENT_PROTOCOL == "ollama":
        assert "response" in data, f"响应体缺 response: {list(data.keys())}"
        print("✅ Ollama 协议 response 字段存在")
    print("🎉 探针全绿，可以开跑")
    return 0


if __name__ == "__main__":
    sys.exit(main())

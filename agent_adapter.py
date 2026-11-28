# agent_adapter.py
"""
把真实 HTTP Agent 适配成 BaseAgent 契约。
支持：openai / openai_stream / custom / ollama / medical_stream / studay_stream 六种协议。

关键设计：
  1. 返回 dict 含 error 字段，runner 检测到 error 直接短路
  2. tool_calls 归一化成 list[dict{name,args,result}]
  3. 非流式协议拿不到真实 TTFT/TPOT 时，用总耗时估算并打 ttft_is_estimated 标记
  4. trace_id 由外部传入，贯通 Langfuse
  5. 支持自定义 base_url（用于 V7/V8 双端对比）
"""
import json
import time
from typing import Any, Dict, List, Optional

import requests

from auth import build_headers, get_cert_config
from config import (
    AGENT_PROTOCOL, AGENT_BASE_URL, AGENT_CHAT_PATH,
    AGENT_MODEL_NAME, AGENT_CONNECT_TIMEOUT, AGENT_READ_TIMEOUT,
    AGENT_MAX_RETRIES, AGENT_RETRY_BACKOFF, AGENT_DRY_RUN,
)
from sut_agent.base_agent import BaseAgent


def _retry_request(method, url, **kwargs):
    """429/5xx 指数退避重试；4xx 不重试。"""
    last_exc = None
    for attempt in range(AGENT_MAX_RETRIES + 1):
        try:
            resp = requests.request(method, url, **kwargs)
            if resp.status_code < 500 and resp.status_code != 429:
                return resp
            last_exc = requests.HTTPError(f"{resp.status_code}: {resp.text[:200]}")
        except (requests.ConnectionError, requests.Timeout) as e:
            last_exc = e
        if attempt < AGENT_MAX_RETRIES:
            time.sleep(AGENT_RETRY_BACKOFF * (2 ** attempt))
    raise last_exc


def _safe_json(s: str) -> dict:
    try:
        return json.loads(s)
    except Exception:
        return {}


def _estimate_tokens(text: str) -> int:
    """studay 的 SSE 不提供 usage，用轻量启发式估算 token 数（CJK≈1.5字/token）。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "一" <= ch <= "鿿")
    other = len(text) - cjk
    return max(1, int(round(cjk / 1.5 + other / 4)))


def _normalize_content(content) -> str:
    """AIMessage.content 可能是 str 或 content block 列表，统一成字符串。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
            elif isinstance(block, str):
                parts.append(block)
        return "".join(parts)
    return str(content)


class HTTPAgentAdapter(BaseAgent):
    def __init__(self, base_url: str = None, trace_id_supplier=None):
        url_to_use = base_url or AGENT_BASE_URL
        if not url_to_use:
            raise ValueError("AGENT_BASE_URL 未配置，也无法从参数获取 base_url")

        self.url = f"{url_to_use.rstrip('/')}{AGENT_CHAT_PATH}"
        self.cert, self.verify = get_cert_config()
        self.trace_id_supplier = trace_id_supplier or (lambda: "")

    # ---------- 请求构造 ----------
    def _build_request(self, query: str, history: Optional[List[dict]], session_id: str) -> dict:
        if AGENT_PROTOCOL in ("openai", "openai_stream"):
            messages = []
            if history:
                messages.extend(history)
            messages.append({"role": "user", "content": query})
            payload = {
                "model": AGENT_MODEL_NAME,
                "messages": messages,
                "temperature": 0.1,
                "stream": AGENT_PROTOCOL == "openai_stream",
            }
            if AGENT_PROTOCOL == "openai_stream":
                payload["stream_options"] = {"include_usage": True}
            return payload
        if AGENT_PROTOCOL == "custom":
            return {"query": query, "session_id": session_id,
                    "history": history or [], "dry_run": AGENT_DRY_RUN}
        if AGENT_PROTOCOL == "ollama":
            return {"model": AGENT_MODEL_NAME, "prompt": query, "stream": False,
                    "options": {"temperature": 0.1}}

        if AGENT_PROTOCOL == "studay_stream":
            # 与 studay index.html / main.py 的请求体完全一致
            return {"query": query, "thread_id": session_id or None}

        if AGENT_PROTOCOL == "medical_stream":
            return {"model": AGENT_MODEL_NAME, "prompt": query, "stream": False,
                    "options": {"temperature": 0.1},
                    "query": query, "thread_id": session_id
                   }


      

        
        raise ValueError(f"未知 AGENT_PROTOCOL: {AGENT_PROTOCOL}")

    # ---------- 响应解析（🔧 已修复 TTFT/TPOT 为空的问题） ----------
    def _parse_response(self, raw: dict, protocol: str, elapsed: float) -> dict:
        """
        非流式协议返回的 ttft/tpot 是『用总耗时估算』的值，
        加 ttft_is_estimated=True 标记，下游可自行区分。
        """
        if protocol == "openai":
            choices = raw.get("choices") or [{}]
            message = choices[0].get("message") or {}
            content = message.get("content", "") or ""

            tool_calls_raw = message.get("tool_calls") or []
            tool_calls = [
                {"name": tc.get("function", {}).get("name", ""),
                 "args": _safe_json(tc.get("function", {}).get("arguments", "{}")),
                 "result": None}
                for tc in tool_calls_raw
            ]

            usage = raw.get("usage") or {}
            completion_tokens = usage.get("completion_tokens", 0) or 0

            # 🔥 非流式兜底：用总耗时近似 TTFT，用总耗时 / 完成 tokens 近似 TPOT
            est_ttft = float(elapsed) if elapsed and elapsed > 0 else 0.0
            est_tpot = (elapsed / completion_tokens) if completion_tokens > 0 else 0.0

            return {
                "answer": content, "tool_calls": tool_calls,
                "tokens": usage.get("total_tokens", 0),
                "prompt_tokens": usage.get("prompt_tokens", 0),
                "completion_tokens": completion_tokens,
                "llm_time": elapsed, "tool_time": 0.0,
                "ttft": est_ttft, "tpot": est_tpot,
                "ttft_is_estimated": True,
            }

        if protocol == "custom":
            answer = raw.get("answer", "")
            tokens = raw.get("tokens", 0) or 0
            completion_tokens = raw.get("completion_tokens", 0) or 0
            raw_ttft = raw.get("ttft")
            raw_tpot = raw.get("tpot")
            is_est = False
            if raw_ttft is None:
                raw_ttft = float(elapsed) if elapsed > 0 else 0.0
                is_est = True
            if raw_tpot is None:
                raw_tpot = (elapsed / completion_tokens) if completion_tokens > 0 else 0.0
                is_est = True
            return {
                "answer": answer,
                "tool_calls": raw.get("tool_calls") or [],
                "tokens": tokens,
                "prompt_tokens": raw.get("prompt_tokens", 0),
                "completion_tokens": completion_tokens,
                "llm_time": raw.get("llm_time", elapsed),
                "tool_time": raw.get("tool_time", 0.0),
                "ttft": float(raw_ttft), "tpot": float(raw_tpot),
                "ttft_is_estimated": is_est,
            }

        if protocol == "ollama":
            eval_count = raw.get("eval_count", 0) or 0
            est_ttft = float(elapsed) if elapsed > 0 else 0.0
            est_tpot = (elapsed / eval_count) if eval_count > 0 else 0.0
            return {
                "answer": raw.get("response", ""),
                "tool_calls": [],
                "tokens": raw.get("eval_count", 0),
                "prompt_tokens": raw.get("prompt_eval_count", 0),
                "completion_tokens": eval_count,
                "llm_time": elapsed, "tool_time": 0.0,
                "ttft": est_ttft, "tpot": est_tpot,
                "ttft_is_estimated": True,
            }

        #data: {"thread_id","content","tool_calls","rag_detail"}
        if protocol == "medical_stream":
            # 原始数据结构：data: {"thread_id","content","tool_calls","rag_detail"}
            eval_count = raw.get("eval_count", 0) or 0
            est_ttft = float(elapsed) if elapsed > 0 else 0.0
            est_tpot = (elapsed / eval_count) if eval_count > 0 else 0.0
            return {
                "thread_id": raw.get("thread_id", ""),
                "content": raw.get("content", ""),
                "tool_calls": raw.get("tool_calls", []),
                "rag_detail": raw.get("rag_detail", {}),
                "answer": raw.get("response", ""),
                "tokens": raw.get("eval_count", 0),
                "prompt_tokens": raw.get("prompt_eval_count", 0),
                "completion_tokens": eval_count,
                "llm_time": elapsed,
                "tool_time": 0.0,
                "ttft": est_ttft,
                "tpot": est_tpot,
                "ttft_is_estimated": True,
             }


        raise ValueError(f"未知协议: {protocol}")

    # ---------- 流式解析（TTFT/TPOT 为真实值） ----------
    def _call_stream(self, payload: dict, headers: dict, session_id: str) -> dict:
        start = time.time()
        first_token_at = None
        chunks: List[str] = []
        usage: Dict[str, Any] = {}
        with requests.post(self.url, headers=headers, json=payload, stream=True,
                           timeout=(AGENT_CONNECT_TIMEOUT, AGENT_READ_TIMEOUT),
                           cert=self.cert, verify=self.verify) as resp:
            resp.raise_for_status()
            for line in resp.iter_lines(decode_unicode=True):
                if not line or not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if "usage" in obj and obj["usage"]:
                    usage = obj["usage"]

                choices = obj.get("choices") or [{}]
                delta = choices[0].get("delta", {}).get("content")
                if delta:
                    if first_token_at is None:
                        first_token_at = time.time()
                    chunks.append(delta)
        end = time.time()
        answer = "".join(chunks)
        llm_time = end - start
        ttft = (first_token_at - start) if first_token_at else None
        tpot = (llm_time - ttft) / len(answer) if (ttft is not None and len(answer) > 1) else None

        # 流式也兜底：万一模型没吐 content（空回答），TTFT 仍有总耗时
        if ttft is None:
            ttft = llm_time
        if tpot is None:
            completion_tokens = usage.get("completion_tokens", 0) or len(answer)
            tpot = (llm_time / completion_tokens) if completion_tokens > 0 else llm_time

        return {
            "answer": answer, "tool_calls": [],
            "tokens": usage.get("total_tokens", 0),
            "prompt_tokens": usage.get("prompt_tokens", 0),
            "completion_tokens": usage.get("completion_tokens", 0),
            "llm_time": llm_time, "tool_time": 0.0,
            "ttft": float(ttft), "tpot": float(tpot),
            "ttft_is_estimated": False,  # 🔥 流式是真实测量
        }

    # ---------- studay SSE（整条消息流，不是 token 流） ----------
    def _build_studay_result(self, answer, tool_names, rag_detail, thread_id,
                             user_query, start, end, first_content_at, done,
                             warning=None):
        llm_time = end - start
        prompt_tokens = _estimate_tokens(user_query or "")
        completion_tokens = _estimate_tokens(answer)
        ttft = (first_content_at - start) if first_content_at else llm_time
        tpot = (llm_time / completion_tokens) if completion_tokens > 0 else llm_time
        return {
            "answer": answer,
            "tool_calls": [{"name": n, "args": {}, "result": None} for n in tool_names],
            "tokens": prompt_tokens + completion_tokens,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "llm_time": llm_time,
            "tool_time": 0.0,
            "ttft": float(ttft),
            "tpot": float(tpot),
            # 客户端确实测到了“首个非空 content”，但它不是模型的真实首 token 延迟
            "ttft_is_estimated": False,
            "ttft_semantics": "first_non_empty_content",
            "tpot_is_estimated": True,
            "tokens_is_estimated": True,
            "thread_id": thread_id,
            "rag_detail": rag_detail,
            "stream_complete": done,
            "warning": warning,
        }

    def _call_studay_stream(self, user_query, payload, headers):
        headers = dict(headers)
        headers["Accept"] = "text/event-stream"
        start = time.time()
        first_content_at = None
        answer = ""
        tool_names: List[str] = []
        rag_detail: List[dict] = []
        thread_id = ""
        event_count = 0
        done = False

        try:
            with requests.post(self.url, headers=headers, json=payload, stream=True,
                               timeout=(AGENT_CONNECT_TIMEOUT, AGENT_READ_TIMEOUT),
                               cert=self.cert, verify=self.verify) as resp:
                if resp.status_code != 200:
                    return {"error": f"HTTP {resp.status_code}: {resp.text[:300]}"}

                # SSE 没带 charset 时 requests 默认按 ISO-8859-1 解码，中文会乱码，手动按 UTF-8
                for raw in resp.iter_lines(decode_unicode=False):
                    if not raw:
                        continue
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[len("data:"):].strip()
                    if data == "[DONE]":
                        done = True
                        break
                    try:
                        obj = json.loads(data)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if not isinstance(obj, dict):
                        continue

                    event_count += 1
                    now = time.time()

                    if obj.get("thread_id"):
                        thread_id = obj["thread_id"]

                    # tool_calls 是字符串数组；最终回答事件通常为空，必须跨事件累积
                    for name in obj.get("tool_calls") or []:
                        if isinstance(name, dict):
                            name = name.get("name")
                        if isinstance(name, str) and name and name not in tool_names:
                            tool_names.append(name)

                    if obj.get("rag_detail"):
                        rag_detail = obj["rag_detail"]

                    content = _normalize_content(obj.get("content"))
                    if content.strip():
                        if first_content_at is None:
                            first_content_at = now
                        answer = content  # 整条消息：取最后一个非空 content，不拼接
            end = time.time()
        except Exception as e:
            if answer.strip():
                return self._build_studay_result(
                    answer, tool_names, rag_detail, thread_id, user_query,
                    start, time.time(), first_content_at, done,
                    warning=f"流中断: {type(e).__name__}: {e}",
                )
            return {"error": f"{type(e).__name__}: {e}"}

        if not answer.strip():
            hint = ("未收到非空 content；优先检查 studay 日志与硬编码 LLM 端点 "
                    "http://192.168.137.1:1234 是否可用")
            return {"error": f"studay SSE 无有效回答 (events={event_count}, "
                             f"done={done}, tools={tool_names}); {hint}"}

        return self._build_studay_result(
            answer, tool_names, rag_detail, thread_id, user_query,
            start, end, first_content_at, done,
        )

    # ---------- 执行入口 ----------
    def run(self, user_query: str, history: Optional[List[dict]] = None,
            session_id: str = "") -> dict:
        trace_id = self.trace_id_supplier() or ""
        payload = self._build_request(user_query, history, session_id)
        body = json.dumps(payload, ensure_ascii=False)
        headers = build_headers(body=body, trace_id=trace_id,
                                idempotency_key=f"{session_id}-{int(time.time())}" if session_id else "")

        try:
            if AGENT_PROTOCOL == "studay_stream":
                if history:
                    print("[studay_stream] studay 请求体没有 history 字段，已忽略 history")
                return self._call_studay_stream(user_query, payload, headers)
            if AGENT_PROTOCOL == "openai_stream":
                return self._call_stream(payload, headers, session_id)
            start = time.time()
            resp = _retry_request("POST", self.url, headers=headers, json=payload,
                                  timeout=(AGENT_CONNECT_TIMEOUT, AGENT_READ_TIMEOUT),
                                  cert=self.cert, verify=self.verify)
            elapsed = time.time() - start

            if resp.status_code != 200:
                return {"error": f"HTTP {resp.status_code}: {resp.text[:300]}"}

            raw_json = resp.json()
            return self._parse_response(raw_json, AGENT_PROTOCOL, elapsed)
        except Exception as e:
            return {"error": f"{type(e).__name__}: {e}"}

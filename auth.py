# auth.py
"""
统一认证头构造。所有对被测 Agent 的请求都必须经过 build_auth_headers()。
支持：none / bearer / apikey / basic / hmac / oauth2 / mtls
"""
import base64
import hashlib
import hmac
import json
import threading
import time
from typing import Dict, Optional

import requests

from config import (
    AGENT_AUTH_TYPE, AGENT_API_KEY, AGENT_API_KEY_HEADER,
    AGENT_BASIC_USER, AGENT_BASIC_PASS, AGENT_HMAC_SECRET,
    AGENT_OAUTH_TOKEN_URL, AGENT_OAUTH_CLIENT_ID, AGENT_OAUTH_CLIENT_SECRET,
    AGENT_MTLS_CERT, AGENT_MTLS_KEY, AGENT_MTLS_CA,
    AGENT_TENANT_ID, AGENT_EXTRA_HEADERS,
)


class _OAuthTokenCache:
    """OAuth2 client_credentials token 缓存，过期前 60s 自动续期。"""

    def __init__(self):
        self._token: Optional[str] = None
        self._expire_at: float = 0.0
        self._lock = threading.Lock()

    def get(self) -> str:
        with self._lock:
            if self._token and time.time() < self._expire_at - 60:
                return self._token
            resp = requests.post(
                AGENT_OAUTH_TOKEN_URL,
                data={
                    "grant_type": "client_credentials",
                    "client_id": AGENT_OAUTH_CLIENT_ID,
                    "client_secret": AGENT_OAUTH_CLIENT_SECRET,
                },
                timeout=10,
            )
            resp.raise_for_status()
            data = resp.json()
            self._token = data["access_token"]
            self._expire_at = time.time() + int(data.get("expires_in", 3600))
            return self._token


_oauth_cache = _OAuthTokenCache()


def build_auth_headers(body: str = "") -> Dict[str, str]:
    """根据 AGENT_AUTH_TYPE 返回认证头。body 用于 HMAC 签名。"""
    if AGENT_AUTH_TYPE == "none":
        return {}
    if AGENT_AUTH_TYPE == "bearer":
        return {"Authorization": f"Bearer {AGENT_API_KEY}"}
    if AGENT_AUTH_TYPE == "apikey":
        return {AGENT_API_KEY_HEADER: AGENT_API_KEY}
    if AGENT_AUTH_TYPE == "basic":
        raw = f"{AGENT_BASIC_USER}:{AGENT_BASIC_PASS}".encode()
        return {"Authorization": f"Basic {base64.b64encode(raw).decode()}"}
    if AGENT_AUTH_TYPE == "hmac":
        ts = str(int(time.time()))
        sign = hmac.new(
            AGENT_HMAC_SECRET.encode(),
            f"{ts}{body}".encode(),
            hashlib.sha256,
        ).hexdigest()
        return {"X-Timestamp": ts, "X-Sign": sign}
    if AGENT_AUTH_TYPE == "oauth2":
        return {"Authorization": f"Bearer {_oauth_cache.get()}"}
    if AGENT_AUTH_TYPE == "mtls":
        return {}  # 证书走 requests 的 cert 参数
    raise ValueError(f"未知 AGENT_AUTH_TYPE: {AGENT_AUTH_TYPE}")


def build_headers(body: str = "", trace_id: str = "", idempotency_key: str = "") -> Dict[str, str]:
    """认证头 + 业务头 + 追踪头。"""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Agent-Eval-Studio/1.0",
    }
    headers.update(build_auth_headers(body))
    if trace_id:
        headers["X-Trace-Id"] = trace_id
        headers["X-Request-Id"] = trace_id
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    if AGENT_TENANT_ID:
        headers["X-Tenant-Id"] = AGENT_TENANT_ID
    try:
        extra = json.loads(AGENT_EXTRA_HEADERS or "{}")
        headers.update({k: str(v) for k, v in extra.items()})
    except Exception:
        pass
    return headers


def get_cert_config():
    """mTLS 时返回 requests 的 cert=(cert, key) 和 verify=ca。"""
    if AGENT_AUTH_TYPE != "mtls":
        return None, True
    cert = (AGENT_MTLS_CERT, AGENT_MTLS_KEY) if AGENT_MTLS_CERT else None
    verify = AGENT_MTLS_CA if AGENT_MTLS_CA else True
    return cert, verify

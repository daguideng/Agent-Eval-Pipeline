#!/usr/bin/env python3
"""LM Studio 路径重写代理（不修改 studay 代码）。

背景：
  studay 硬编码 base_url = http://192.168.137.1:1234，langchain-openai
  会请求 http://192.168.137.1:1234/chat/completions；
  但 LM Studio 只在 /v1/chat/completions 提供接口。

用法：
  1. 本代理监听 127.0.0.1:1235；
  2. 启动 studay 时注入 HTTP_PROXY=http://127.0.0.1:1235；
  3. 代理把 /chat/completions 重写为 /v1/chat/completions 后转发。

只影响 studay 进程的 LLM 出口，不修改 studay 的任何文件。
"""
import argparse
import http.server
import urllib.parse

import requests

# 逐跳头 + 由本代理重新生成的头；不向上游透传，也不回传给客户端
DROP_HEADERS = {
    "connection", "proxy-connection", "keep-alive", "te", "trailer", "upgrade",
    "host", "content-length", "transfer-encoding", "content-encoding",
}


class RewriteProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    upstream = "http://192.168.137.1:1234"
    session = requests.Session()
    session.trust_env = False  # 代理自身不要再走环境变量里的代理

    def log_message(self, fmt, *args):
        print(f"[llm-path-proxy] {self.command} {self.path} :: {fmt % args}", flush=True)

    def _target_url(self) -> str:
        raw = self.path
        if raw.startswith(("http://", "https://")):
            parsed = urllib.parse.urlsplit(raw)
            path, query = parsed.path or "/", parsed.query
        else:
            path, _, query = raw.partition("?")

        # 核心重写：LM Studio 的接口在 /v1 下
        if path == "/chat/completions":
            path = "/v1/chat/completions"

        url = self.upstream.rstrip("/") + path
        return f"{url}?{query}" if query else url

    def _forward(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in DROP_HEADERS}

        try:
            resp = self.session.request(
                self.command, self._target_url(), headers=headers, data=body,
                timeout=600, allow_redirects=False,
            )
        except Exception as e:
            msg = f"proxy upstream error: {type(e).__name__}: {e}".encode("utf-8")
            self.send_response(502)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)
            return

        data = resp.content
        self.send_response(resp.status_code)
        for k, v in resp.headers.items():
            if k.lower() not in DROP_HEADERS:
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = _forward
    do_POST = _forward
    do_PUT = _forward
    do_DELETE = _forward


class ThreadingServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    parser = argparse.ArgumentParser(description="Rewrite /chat/completions -> /v1/chat/completions")
    parser.add_argument("--listen", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=1235)
    parser.add_argument("--upstream", default="http://192.168.137.1:1234")
    args = parser.parse_args()

    RewriteProxyHandler.upstream = args.upstream
    server = ThreadingServer((args.listen, args.port), RewriteProxyHandler)
    print(f"[llm-path-proxy] listening on http://{args.listen}:{args.port} "
          f"-> {args.upstream} (rewrite /chat/completions -> /v1/chat/completions)",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

# mock_proxy.py
import json
import requests
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

TARGET_URL = "http://172.31.49.153:8086/m1/8232819-7993444-default/api/user/info/get"

class H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'ok')

    def do_POST(self):
        n = int(self.headers.get('Content-Length', 0))
        body = json.loads(self.rfile.read(n))
        
        try:
            session = requests.Session()
            session.trust_env = False  
            res = session.get(TARGET_URL, timeout=(5, 15))
            res.raise_for_status()
            mock_data = res.json()
            
            tags = ", ".join(mock_data.get("data", {}).get("tags", []))
            answer_text = f"已成功获取用户信息。标签为: {tags}"
        except Exception as e:
            answer_text = f"API请求失败: {e}"

        resp = {
            'choices': [{'message': {'content': answer_text, 'tool_calls': []}}],
            'usage': {'total_tokens': 20, 'prompt_tokens': 10, 'completion_tokens': 10}
        }
        
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(resp).encode())

if __name__ == "__main__":
    print(f"🚀 启动真实 API 代理，监听 9999 端口")
    ThreadingHTTPServer(('127.0.0.1', 9999), H).serve_forever()

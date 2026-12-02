#!/usr/bin/env python3
"""RepoDoctor Web 服务：Python 标准库 http.server + 静态前端。

    python3 server.py [--port 8000]

GET  /            -> web/index.html
POST /api/check   body {"repo": "owner/repo"} -> JSON 体检结果
GET  /api/health  -> {"status": "ok"}

只读：服务端只调 GitHub API 做检查，不写任何仓库、不执行仓库内容。
"""
import argparse
import json
import os
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from repodoctor import analyze, parse_repo_spec, GitHubError, RateLimitError  # noqa: E402

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web")


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=WEB_DIR, **kw)

    def log_message(self, *a):
        pass  # 安静日志

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/health":
            return self._json(200, {"status": "ok"})
        if self.path == "/":
            self.path = "/index.html"
        return super().do_GET()

    def do_POST(self):
        if self.path != "/api/check":
            return self._json(404, {"error": "unknown endpoint"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            owner, repo = parse_repo_spec(data.get("repo", ""))
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        except Exception:
            return self._json(400, {"error": "请求体不是合法 JSON"})
        try:
            res = analyze(owner, repo)
        except RateLimitError as e:
            return self._json(429, {"error": str(e)})
        except GitHubError as e:
            return self._json(502, {"error": str(e)})
        return self._json(200, res)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"RepoDoctor Web: http://{args.host}:{args.port}  (Ctrl+C 停止)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()

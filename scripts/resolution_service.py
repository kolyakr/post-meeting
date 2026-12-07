"""Internal HTTP adapter for owner and deadline resolution."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os

from resolution import resolve_actions


def process_request(request):
    if not isinstance(request, dict) or not isinstance(request.get("meeting"), dict) or not isinstance(request.get("actions"), list) or not isinstance(request.get("assignable_users"), dict):
        raise ValueError("Invalid resolution request")
    try:
        return {"meeting": request["meeting"],
                "actions": resolve_actions(request["meeting"], request["actions"], request["assignable_users"])}
    except (KeyError, TypeError) as exc:
        raise ValueError("Invalid resolution request") from exc


def main():
    request_limit = int(os.environ.get("RESOLUTION_REQUEST_LIMIT_BYTES", "5000000"))

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/resolve":
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > request_limit:
                    raise ValueError("Invalid request size")
                result = process_request(json.loads(self.rfile.read(length)))
            except (ValueError, KeyError, TypeError, UnicodeError):
                self.send_error(400, "Resolution request rejected")
                return
            content = json.dumps(result, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, format, *args):
            pass

    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()


if __name__ == "__main__":
    main()

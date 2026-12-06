"""演示档告警接收器：接收 Alertmanager webhook，落 JSONL 供查看。

零依赖（stdlib http.server），不做任何业务处理——它的存在是为了让
"告警通道"这条链路在本机可以真实走通并留下可查证据：
    Prometheus 告警 → Alertmanager → HTTP POST /alert → data/alerts.jsonl

启动：python deploy/alert-receiver.py [--port 8041] [--data deploy/data]
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_DATA: Path = Path("deploy/data")
_ALERTS = _DATA / "alerts.jsonl"


def _now_iso() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="milliseconds")


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        if self.path.rstrip("/") != "/alert":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8", errors="replace"))
        except (json.JSONDecodeError, UnicodeDecodeError, OSError):
            self.send_error(400, "body is not valid JSON")
            return
        if not isinstance(payload, dict):
            self.send_error(400, "body must be a JSON object")
            return
        record = {"ts": _now_iso(), "source": "alertmanager", "payload": payload}
        try:
            _ALERTS.parent.mkdir(parents=True, exist_ok=True)
            with open(_ALERTS, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as exc:
            print(f"[alert-receiver] 落盘失败：{exc}", file=sys.stderr)
            self.send_error(500)
            return
        names = [
            (a.get("labels") or {}).get("alertname", "?")
            for a in (payload.get("alerts") or [])
            if isinstance(a, dict)
        ]
        print(f"[alert-receiver] {_now_iso()} 收到 {len(names)} 条告警：{', '.join(names)}")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"[alert-receiver] {fmt % args}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Alertmanager 演示 webhook 接收器")
    parser.add_argument("--port", type=int, default=8041)
    parser.add_argument("--data", default="deploy/data", help="JSONL 落盘目录")
    args = parser.parse_args()
    global _DATA, _ALERTS
    _DATA = Path(args.data)
    _ALERTS = _DATA / "alerts.jsonl"
    server = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    print(f"[alert-receiver] 监听 0.0.0.0:{args.port}，告警写入 {_ALERTS}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

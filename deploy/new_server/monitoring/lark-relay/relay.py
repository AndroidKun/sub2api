#!/usr/bin/env python3
"""Alertmanager webhook -> Lark custom bot relay.

仅监听 127.0.0.1，把 Alertmanager 的 JSON 转成 Lark 文本消息。
"""

import json
import os
import sys
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

WEBHOOK = os.environ.get("LARK_WEBHOOK_URL", "").strip()
LISTEN = os.environ.get("LARK_RELAY_LISTEN", "127.0.0.1:8095")
MAX_TEXT = 3000
MAX_ALERTS = 10

SEVERITY_ICON = {"critical": "🔴", "warning": "🟠", "info": "🔵"}


def format_alert(alert):
    status = alert.get("status", "firing")
    labels = alert.get("labels", {})
    ann = alert.get("annotations", {})
    name = labels.get("alertname", "unknown")
    sev = labels.get("severity", "warning")
    icon = SEVERITY_ICON.get(sev, "⚪")
    state = "【告警】" if status == "firing" else "【已恢复】"

    lines = [
        f"{icon} {state}{name} ({sev})",
        f"摘要: {ann.get('summary', '')}",
        f"详情: {ann.get('description', '')}",
    ]
    keep = ["instance", "device", "mountpoint", "name"]
    extra = ", ".join(f"{k}={labels[k]}" for k in keep if k in labels)
    if extra:
        lines.append(f"标签: {extra}")
    if status == "firing" and alert.get("startsAt"):
        lines.append(f"开始: {alert['startsAt']}")
    if status == "resolved" and alert.get("endsAt"):
        lines.append(f"恢复: {alert['endsAt']}")
    return "\n".join(line for line in lines if line)


def build_text(payload):
    alerts = payload.get("alerts", [])
    common = payload.get("commonAnnotations", {})
    title = common.get("summary") or "服务器监控告警"
    head = f"📣 {title}\n状态: {payload.get('status', '')}，共 {len(alerts)} 条"

    chunks = [head]
    for alert in alerts[:MAX_ALERTS]:
        chunks.append("———")
        chunks.append(format_alert(alert))
    if len(alerts) > MAX_ALERTS:
        chunks.append(f"… 其余 {len(alerts) - MAX_ALERTS} 条省略")

    text = "\n".join(chunks)
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT - 20] + "\n…（已截断）"
    return text


def send_lark(text):
    if not WEBHOOK:
        sys.stderr.write("LARK_WEBHOOK_URL 未配置\n")
        return False
    body = json.dumps({"msg_type": "text", "content": {"text": text}}).encode()
    req = urllib.request.Request(
        WEBHOOK, data=body, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode() or "{}")
        code = data.get("code", data.get("StatusCode", 0))
        if code not in (0, None):
            sys.stderr.write(f"Lark 返回错误: {data}\n")
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"发送 Lark 失败: {exc}\n")
        return False


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path not in ("/alertmanager", "/"):
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw)
        except ValueError:
            self.send_response(400)
            self.end_headers()
            return

        ok = send_lark(build_text(payload))
        self.send_response(200 if ok else 502)
        self.end_headers()
        self.wfile.write(b"ok" if ok else b"lark failed")

    def do_GET(self):
        if self.path == "/healthz":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


def main():
    host, port = LISTEN.rsplit(":", 1)
    server = HTTPServer((host, int(port)), Handler)
    sys.stderr.write(f"lark-relay listening on {LISTEN}\n")
    server.serve_forever()


if __name__ == "__main__":
    main()

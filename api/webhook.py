"""
Vercel Serverless Function entry point for the Meta WhatsApp auto-reply webhook.

Endpoints (via vercel.json):
- GET  /webhook  -> Meta verification handshake
- POST /webhook  -> Incoming WhatsApp message auto-reply
- GET  /health   -> Simple health check
"""

from __future__ import annotations

import json
import os
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# Ensure project root is importable on Vercel
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from whatsapp_engine import generate_auto_reply, send_whatsapp_message
from whatsapp_webhook import _extract_incoming_messages, _verify_signature

CONFIG_PATH = ROOT_DIR / "whatsapp_config.json"


def _load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


class handler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, data: dict) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, code: int, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)

        if "hub.mode" in params or parsed.path.endswith("/webhook"):
            mode = (params.get("hub.mode") or [""])[0]
            token = (params.get("hub.verify_token") or [""])[0]
            challenge = (params.get("hub.challenge") or [""])[0]
            expected_token = os.getenv("WHATSAPP_VERIFY_TOKEN", "").strip()

            if mode == "subscribe" and expected_token and token == expected_token:
                self._send_text(200, challenge)
                return
            self._send_text(403, "Verification failed")
            return

        self._send_json(200, {"status": "ok", "platform": "vercel"})

    def do_POST(self) -> None:
        content_len = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(content_len) if content_len > 0 else b""

        if not _verify_signature(raw_body, self.headers.get("X-Hub-Signature-256")):
            self._send_json(403, {"error": "Invalid signature"})
            return

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except json.JSONDecodeError:
            self._send_json(400, {"error": "Invalid JSON"})
            return

        try:
            cfg = _load_config()
            incoming = _extract_incoming_messages(payload)
        except Exception as exc:
            print(f"[ERROR] Failed to process webhook payload: {exc}")
            self._send_json(200, {"status": "ignored", "reason": str(exc)})
            return

        for msg in incoming:
            reply_text = generate_auto_reply(msg["text"], cfg, sender_name=msg["name"])
            reply_payload = {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": msg["from"],
                "type": "text",
                "text": {"preview_url": True, "body": reply_text},
            }
            ok, out_id, err = send_whatsapp_message(msg["from"], reply_payload)
            status = f"SENT ({out_id})" if ok else f"FAIL ({err})"
            print(f"[AUTO-REPLY] {msg['from']} asked {msg['text']!r} -> {status}")

        self._send_json(200, {"status": "ok", "processed": len(incoming)})

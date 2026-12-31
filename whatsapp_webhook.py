"""
Real-time Meta WhatsApp Business Cloud API Webhook Auto-Reply Server.

Uses only Python's standard library (zero extra packages needed).
- GET  /webhook  -> Meta verification handshake (hub.verify_token / hub.challenge)
- POST /webhook  -> Receives incoming WhatsApp messages and sends tailored auto-replies
- GET  /health   -> Simple health check

Local testing (no Meta webhook needed):
    python whatsapp_webhook.py --test-reply "What is the price of Pro?"

Run webhook server:
    python whatsapp_webhook.py --port 8000
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from dotenv import load_dotenv

from whatsapp_engine import (
    LOGS_DIR,
    generate_auto_reply,
    send_whatsapp_message,
)

load_dotenv()

REPLIES_LOG_FILE = LOGS_DIR / "whatsapp_replies.jsonl"
DEFAULT_CONFIG_PATH = "whatsapp_config.json"

# Track processed Meta message IDs to avoid replying twice on webhook retries
_SEEN_MSG_IDS: set[str] = set()
_MAX_SEEN_IDS = 5000


def _load_config(config_path: str) -> dict:
    return json.loads(Path(config_path).read_text(encoding="utf-8"))


def _log_reply(entry: dict) -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    record = {"timestamp": datetime.now().isoformat(timespec="seconds"), **entry}
    with open(REPLIES_LOG_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def _verify_signature(raw_body: bytes, sig_header: str | None) -> bool:
    """Verify Meta X-Hub-Signature-256 if WHATSAPP_APP_SECRET is configured."""
    app_secret = os.getenv("WHATSAPP_APP_SECRET", "").strip()
    if not app_secret:
        return True
    if not sig_header or not sig_header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    provided = sig_header.split("=", 1)[1].strip()
    return hmac.compare_digest(expected, provided)


def _extract_incoming_messages(payload: dict) -> list[dict]:
    """Extract normalized incoming message dicts from Meta webhook JSON."""
    results: list[dict] = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            contacts = {
                c.get("wa_id"): c.get("profile", {}).get("name", "")
                for c in value.get("contacts", [])
            }
            for msg in value.get("messages", []):
                msg_id = msg.get("id", "")
                sender = msg.get("from", "")
                msg_type = msg.get("type", "")
                text = ""
                if msg_type == "text":
                    text = msg.get("text", {}).get("body", "")
                elif msg_type == "interactive":
                    inter = msg.get("interactive", {})
                    text = (
                        inter.get("button_reply", {}).get("title")
                        or inter.get("list_reply", {}).get("title")
                        or ""
                    )
                elif msg_type == "button":
                    text = msg.get("button", {}).get("text", "")

                if sender and text:
                    results.append(
                        {
                            "id": msg_id,
                            "from": sender,
                            "name": contacts.get(sender, ""),
                            "text": text,
                            "type": msg_type,
                        }
                    )
    return results


def make_handler(config_path: str):
    class WhatsAppWebhookHandler(BaseHTTPRequestHandler):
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
            if parsed.path == "/health":
                self._send_json(200, {"status": "ok"})
                return

            if parsed.path == "/webhook":
                params = parse_qs(parsed.query)
                mode = (params.get("hub.mode") or [""])[0]
                token = (params.get("hub.verify_token") or [""])[0]
                challenge = (params.get("hub.challenge") or [""])[0]
                expected_token = os.getenv("WHATSAPP_VERIFY_TOKEN", "").strip()

                if mode == "subscribe" and expected_token and token == expected_token:
                    self._send_text(200, challenge)
                    return
                self._send_text(403, "Verification failed")
                return

            self._send_json(404, {"error": "Not found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path != "/webhook":
                self._send_json(404, {"error": "Not found"})
                return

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
                cfg = _load_config(config_path)
                incoming = _extract_incoming_messages(payload)
            except Exception as exc:
                print(f"[ERROR] Failed to process webhook payload: {exc}")
                self._send_json(200, {"status": "ignored", "reason": str(exc)})
                return

            for msg in incoming:
                msg_id = msg["id"]
                if msg_id and msg_id in _SEEN_MSG_IDS:
                    continue
                if msg_id:
                    if len(_SEEN_MSG_IDS) >= _MAX_SEEN_IDS:
                        _SEEN_MSG_IDS.clear()
                    _SEEN_MSG_IDS.add(msg_id)

                reply_text = generate_auto_reply(msg["text"], cfg, sender_name=msg["name"])
                reply_payload = {
                    "messaging_product": "whatsapp",
                    "recipient_type": "individual",
                    "to": msg["from"],
                    "type": "text",
                    "text": {"preview_url": True, "body": reply_text},
                }

                ok, out_id, err = send_whatsapp_message(msg["from"], reply_payload)
                _log_reply(
                    {
                        "incoming_id": msg_id,
                        "from": msg["from"],
                        "name": msg["name"],
                        "incoming_text": msg["text"],
                        "reply_text": reply_text,
                        "sent": ok,
                        "reply_message_id": out_id,
                        "error": err,
                    }
                )
                status = "SENT" if ok else f"FAIL ({err})"
                print(f"[AUTO-REPLY] {msg['from']} asked {msg['text']!r} -> {status}")

            # Always return 200 quickly so Meta doesn't keep retrying
            self._send_json(200, {"status": "ok", "processed": len(incoming)})

        def log_message(self, format: str, *args) -> None:
            print(f"[HTTP] {self.address_string()} - {format % args}")

    return WhatsAppWebhookHandler


def main() -> None:
    parser = argparse.ArgumentParser(description="Meta WhatsApp Webhook Auto-Reply Server")
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH, help="Path to whatsapp_config.json")
    parser.add_argument("--host", default="0.0.0.0", help="Host to bind (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8000, help="Port to listen on (default: 8000)")
    parser.add_argument("--test-reply", default="", help="Test auto-reply locally with a sample customer question")
    args = parser.parse_args()

    if args.test_reply:
        cfg = _load_config(args.config)
        print(f"Customer: {args.test_reply}\n")
        print("Auto-reply:")
        print(generate_auto_reply(args.test_reply, cfg, sender_name="Rohan"))
        return

    server = ThreadingHTTPServer((args.host, args.port), make_handler(args.config))
    print(f"[READY] WhatsApp webhook server listening on http://{args.host}:{args.port}")
    print("  GET  /health   -> health check")
    print("  GET  /webhook  -> Meta verification")
    print("  POST /webhook  -> incoming message auto-reply")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[STOP] Shutting down webhook server.")
        server.server_close()


if __name__ == "__main__":
    main()

"""
Meta WhatsApp Business Cloud API engine for Automate Talk and Win.

Supports:
- Phone number normalization (handles Excel floats like 9800000001.0, spaces, dashes, +prefix)
- Dynamic message rendering using company config + per-row sheet values (including custom Q&A/program lookup)
- Approved Meta template messages (required for bulk/business-initiated sends) and plain text messages
- Dry-run mode, rate limiting, retries on 429/5xx, and audit logging to logs/whatsapp_sent.jsonl
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

ROOT_DIR = Path(__file__).resolve().parent
LOGS_DIR = ROOT_DIR / "logs"
WA_LOG_FILE = LOGS_DIR / "whatsapp_sent.jsonl"

DEFAULT_API_VERSION = "v21.0"


def normalize_phone(raw_value: Any, default_country_code: str = "91") -> str:
    """
    Normalize a phone number from Excel/CSV/Google Sheets to digits-only E.164 (no '+').
    Examples:
        '+91 98000-00001' -> '919800000001'
        9800000001.0      -> '919800000001'
        '09800000001'     -> '919800000001'
    Returns empty string if invalid/empty.
    """
    if raw_value is None:
        return ""
    text = str(raw_value).strip()
    if not text or text.lower() in {"nan", "none", "null"}:
        return ""

    # Strip trailing ".0" introduced when Excel/pandas reads numbers as floats
    if re.fullmatch(r"\d+\.0+", text):
        text = text.split(".", 1)[0]

    digits = re.sub(r"\D", "", text)
    if not digits:
        return ""

    # Strip single leading trunk '0' (e.g., 09800000001)
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]

    cc = re.sub(r"\D", "", str(default_country_code))
    if len(digits) == 10 and cc:
        digits = f"{cc}{digits}"

    # E.164 valid range: 8 to 15 digits
    if not (8 <= len(digits) <= 15):
        return ""
    return digits


def _safe_str(val: Any) -> str:
    if val is None:
        return ""
    text = str(val).strip()
    return "" if text.lower() in {"nan", "none", "null"} else text


def build_message_context(row: dict[str, Any], cfg: dict[str, Any]) -> dict[str, str]:
    """
    Combine company defaults, optional program-specific catalog lookup,
    and per-row sheet values so every recipient gets tailored info.
    """
    company = cfg.get("company", {})
    programs = cfg.get("programs", {})
    faq = cfg.get("faq", {})

    # Start with company defaults
    ctx: dict[str, str] = {
        "company_name": _safe_str(company.get("name")),
        "company_details": _safe_str(company.get("details")),
        "company_website": _safe_str(company.get("website")),
        "company_contact": _safe_str(company.get("contact")),
        "default_program": _safe_str(company.get("default_program")),
        "default_prices": _safe_str(company.get("default_prices")),
    }

    # Add all row columns (lowercased alias + original key)
    row_lower: dict[str, str] = {}
    for k, v in row.items():
        s = _safe_str(v)
        ctx[str(k)] = s
        row_lower[str(k).strip().lower()] = s

    # Friendly fallbacks for common fields
    ctx["name"] = row_lower.get("name") or row_lower.get("customer_name") or row_lower.get("full name") or "there"

    # Dynamic program/price lookup: if row specifies a program (or fall back to default_program), pull matching catalog details
    program_key = (
        row_lower.get("program")
        or row_lower.get("interested_program")
        or row_lower.get("course")
        or row_lower.get("plan")
        or ctx["default_program"]
        or ""
    )
    matched_program = None
    if program_key and isinstance(programs, dict):
        for p_name, p_info in programs.items():
            if p_name.strip().lower() == program_key.lower() or p_name.strip().lower() in program_key.lower():
                matched_program = (p_name, p_info)
                break

    if matched_program:
        p_name, p_info = matched_program
        ctx["program"] = p_name
        ctx["program_details"] = _safe_str(p_info.get("details"))
        ctx["price"] = row_lower.get("price") or _safe_str(p_info.get("price"))
    else:
        ctx["program"] = program_key or ctx["default_program"]
        ctx["program_details"] = _safe_str(row_lower.get("program_details")) or ctx["company_details"]
        ctx["price"] = row_lower.get("price") or ctx["default_prices"]

    # Dynamic question/answer lookup if row has a question/inquiry column
    question = row_lower.get("question") or row_lower.get("query") or row_lower.get("inquiry") or ""
    answer = ""
    if question and isinstance(faq, dict):
        q_low = question.lower()
        for keyword, faq_answer in faq.items():
            if keyword.strip().lower() in q_low:
                answer = _safe_str(faq_answer)
                break
    ctx["question"] = question
    ctx["custom_answer"] = answer

    return ctx


class _SafeDict(dict):
    def __missing__(self, key: str) -> str:
        return ""


def render_text_message(row: dict[str, Any], cfg: dict[str, Any]) -> str:
    """Render a welcome/details/program/price text message for a single row."""
    ctx = build_message_context(row, cfg)
    template = cfg.get("text_template", "")
    message = template.format_map(_SafeDict(ctx)).strip()

    # Append dynamic FAQ answer if the row had a matching question
    if ctx.get("custom_answer"):
        message += f"\n\nRegarding your question: {ctx['custom_answer']}"
    return message


def render_template_parameters(row: dict[str, Any], cfg: dict[str, Any]) -> list[str]:
    """
    Build ordered body parameter strings for an approved Meta WhatsApp template.
    Meta rejects empty strings/newlines/tabs inside template parameters.
    """
    ctx = build_message_context(row, cfg)
    param_keys = cfg.get("meta_template", {}).get(
        "body_parameters",
        ["name", "company_name", "program", "price", "company_details"],
    )
    params: list[str] = []
    for expr in param_keys:
        if "{" in expr and "}" in expr:
            raw = expr.format_map(_SafeDict(ctx))
        else:
            raw = ctx.get(expr, "")
        # Meta Cloud API requires non-empty single-line parameter values
        cleaned = re.sub(r"\s+", " ", raw).strip() or "N/A"
        params.append(cleaned[:1024])
    return params


def build_payload(to_phone: str, row: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    """Construct the JSON payload for Meta WhatsApp Business Cloud API."""
    msg_type = cfg.get("message_type", "template").strip().lower()

    if msg_type == "template":
        tpl = cfg.get("meta_template", {})
        template_name = tpl.get("name", "").strip()
        language_code = tpl.get("language_code", "en_US").strip()
        if not template_name:
            raise ValueError("meta_template.name is required when message_type='template'.")

        params = render_template_parameters(row, cfg)
        components = []
        if params:
            components.append(
                {
                    "type": "body",
                    "parameters": [{"type": "text", "text": p} for p in params],
                }
            )

        return {
            "messaging_product": "whatsapp",
            "to": to_phone,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": language_code},
                "components": components,
            },
        }

    if msg_type == "text":
        body = render_text_message(row, cfg)
        if not body:
            raise ValueError("Rendered text message is empty.")
        return {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone,
            "type": "text",
            "text": {"preview_url": True, "body": body},
        }

    raise ValueError(f"Unsupported message_type '{msg_type}'. Use 'template' or 'text'.")


def send_whatsapp_message(
    to_phone: str,
    payload: dict[str, Any],
    access_token: str | None = None,
    phone_number_id: str | None = None,
    api_version: str | None = None,
    max_retries: int = 3,
    timeout: int = 20,
) -> tuple[bool, str, str]:
    """
    Send a message via Meta WhatsApp Business Cloud API.
    Returns (success, message_id, error_message).
    """
    token = access_token or os.getenv("WHATSAPP_ACCESS_TOKEN", "").strip()
    phone_id = phone_number_id or os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    version = api_version or os.getenv("WHATSAPP_API_VERSION", DEFAULT_API_VERSION).strip()

    if not token or not phone_id:
        return (
            False,
            "",
            "Missing WHATSAPP_ACCESS_TOKEN or WHATSAPP_PHONE_NUMBER_ID in .env",
        )

    url = f"https://graph.facebook.com/{version}/{phone_id}/messages"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    last_err = ""
    for attempt in range(1, max_retries + 1):
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
            if resp.status_code in (200, 201):
                data = resp.json()
                messages = data.get("messages") or []
                msg_id = messages[0].get("id", "") if messages else ""
                return True, msg_id, ""

            # Retry on rate limit (429) or transient server errors (5xx)
            if resp.status_code == 429 or resp.status_code >= 500:
                last_err = f"HTTP {resp.status_code}: {resp.text[:300]}"
                if attempt < max_retries:
                    time.sleep(2 ** attempt)
                    continue
                return False, "", last_err

            # Non-retryable client error (e.g., invalid token, unapproved template, bad phone)
            try:
                err_obj = resp.json().get("error", {})
                err_msg = err_obj.get("message") or resp.text[:300]
                err_code = err_obj.get("code", "")
                return False, "", f"HTTP {resp.status_code} (code {err_code}): {err_msg}"
            except Exception:
                return False, "", f"HTTP {resp.status_code}: {resp.text[:300]}"

        except requests.RequestException as exc:
            last_err = str(exc)
            if attempt < max_retries:
                time.sleep(2 ** attempt)
                continue
            return False, "", last_err

    return False, "", last_err


def generate_auto_reply(
    incoming_text: str,
    cfg: dict[str, Any],
    sender_name: str = "",
) -> str:
    """
    Generate a tailored auto-reply for an incoming WhatsApp message
    using company details, programs, prices, and FAQ rules from whatsapp_config.json.
    """
    text = (incoming_text or "").strip()
    low = text.lower()
    company = cfg.get("company", {})
    programs = cfg.get("programs", {}) if isinstance(cfg.get("programs"), dict) else {}
    faq = cfg.get("faq", {}) if isinstance(cfg.get("faq"), dict) else {}

    name = _safe_str(sender_name) or "there"
    comp_name = _safe_str(company.get("name")) or "our team"
    comp_details = _safe_str(company.get("details"))
    comp_website = _safe_str(company.get("website"))
    comp_contact = _safe_str(company.get("contact"))
    default_prices = _safe_str(company.get("default_prices"))

    menu = (
        "Reply with any of these:\n"
        "• *about* — Company details\n"
        "• *programs* — Available programs\n"
        "• *price* — Pricing & fee info\n"
        "• *contact* — Talk to our team"
    )

    # 1. Exact word-boundary match against a specific program name first
    for p_name, p_info in programs.items():
        p_low = p_name.strip().lower()
        if p_low and re.search(rf"\b{re.escape(p_low)}\b", low):
            p_details = _safe_str(p_info.get("details"))
            p_price = _safe_str(p_info.get("price"))
            lines = [f"*{p_name} Program — {comp_name}*"]
            if p_details:
                lines.append(p_details)
            if p_price:
                lines.append(f"Price: {p_price}")
            if comp_website:
                lines.append(f"Website: {comp_website}")
            if comp_contact:
                lines.append(f"Questions or enrollment? Contact {comp_contact}.")
            return "\n\n".join(lines)

    # 2. Custom FAQ keyword matches from whatsapp_config.json
    faq_matches = [
        _safe_str(answer)
        for keyword, answer in faq.items()
        if keyword.strip().lower() and re.search(rf"\b{re.escape(keyword.strip().lower())}\b", low)
    ]
    if faq_matches:
        reply = "\n\n".join(faq_matches)
        if comp_contact:
            reply += f"\n\nNeed more help? Contact {comp_contact}."
        return reply

    # 3. Intent matches (greeting / about / programs / pricing / contact)
    if re.search(r"\b(hi|hello|hey|namaste|good morning|good afternoon|good evening|start|menu)\b", low):
        lines = [f"Hi {name}! Welcome to *{comp_name}*."]
        if comp_details:
            lines.append(comp_details)
        lines.append(menu)
        return "\n\n".join(lines)

    if re.search(r"\b(about|company|details|info|information|who are you)\b", low):
        lines = [f"*About {comp_name}*"]
        if comp_details:
            lines.append(comp_details)
        if default_prices:
            lines.append(f"Pricing: {default_prices}")
        if comp_website:
            lines.append(f"Website: {comp_website}")
        if comp_contact:
            lines.append(f"Contact: {comp_contact}")
        return "\n\n".join(lines)

    if re.search(r"\b(program|programs|course|courses|plan|plans|service|services)\b", low):
        lines = [f"*Programs at {comp_name}*"]
        if programs:
            for p_name, p_info in programs.items():
                p_details = _safe_str(p_info.get("details"))
                p_price = _safe_str(p_info.get("price"))
                entry = f"• *{p_name}*"
                if p_price:
                    entry += f" ({p_price})"
                if p_details:
                    entry += f" — {p_details}"
                lines.append(entry)
        else:
            lines.append(_safe_str(company.get("default_program")) or comp_details)
        lines.append("Reply with a program name for full details, or type *contact* to speak with us.")
        return "\n\n".join(lines)

    if re.search(r"\b(price|prices|pricing|cost|fee|fees|charge|charges|payment|emi)\b", low):
        lines = [f"*Pricing — {comp_name}*"]
        if default_prices:
            lines.append(default_prices)
        if programs:
            for p_name, p_info in programs.items():
                p_price = _safe_str(p_info.get("price"))
                if p_price:
                    lines.append(f"• {p_name}: {p_price}")
        if comp_contact:
            lines.append(f"For offers or payment options, reply here or contact {comp_contact}.")
        return "\n\n".join(lines)

    if re.search(r"\b(contact|call|phone|email|human|agent|support|help|talk)\b", low):
        lines = [f"*Contact {comp_name}*"]
        if comp_contact:
            lines.append(f"Phone/WhatsApp: {comp_contact}")
        if comp_website:
            lines.append(f"Website: {comp_website}")
        lines.append("Our team will get back to you shortly.")
        return "\n\n".join(lines)

    # 4. Polite fallback
    lines = [
        f"Thanks for messaging *{comp_name}*, {name}! I didn't catch that exact question.",
        menu,
    ]
    if comp_contact:
        lines.append(f"Or reach our team directly at {comp_contact}.")
    return "\n\n".join(lines)


def log_whatsapp_event(entry: dict[str, Any]) -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    record = {"timestamp": datetime.now().isoformat(timespec="seconds"), **entry}
    with open(WA_LOG_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")

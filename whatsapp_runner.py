"""
Bulk WhatsApp sender reading directly from Excel/CSV or Google Sheets.

Features:
- Reuses sheets_engine.py (supports .xlsx, .xlsm, .xls, .csv, and Google Sheets)
- Skips rows already marked 'sent' in wa_status so customers aren't messaged twice
- Deduplicates phone numbers within a run
- Supports Meta WhatsApp Business Cloud API template & text modes
- Writes wa_status, wa_message_id, wa_sent_at, wa_error back to the source sheet
- Supports --dry-run preview, --limit N, and --every-minutes N

Examples:
    python whatsapp_runner.py --config whatsapp_config.json --dry-run
    python whatsapp_runner.py --config whatsapp_config.json --limit 10
    python whatsapp_runner.py --config whatsapp_config.json --every-minutes 5
"""

from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime
from pathlib import Path

import pandas as pd
import requests
from dotenv import load_dotenv

from sheets_engine import (
    read_google_sheet,
    read_local_file,
    write_google_sheet,
    write_local_file,
)
from whatsapp_engine import (
    build_payload,
    log_whatsapp_event,
    normalize_phone,
    render_text_message,
    send_whatsapp_message,
)

load_dotenv()

TRACKING_COLS = ["wa_status", "wa_message_id", "wa_sent_at", "wa_error"]


def _load_sheet(source_cfg: dict) -> pd.DataFrame:
    src_type = source_cfg["type"]
    if src_type == "local":
        # Read phone numbers and IDs as strings where possible to keep leading '+' / zeros
        path = Path(source_cfg["path"])
        suffix = path.suffix.lower()
        if suffix == ".csv":
            return pd.read_csv(path, dtype=str).fillna("")
        if suffix in {".xlsx", ".xlsm", ".xls"}:
            return read_local_file(source_cfg["path"], source_cfg.get("sheet_name"))
        raise ValueError(f"Unsupported file format: {suffix}")
    if src_type == "gsheet":
        return read_google_sheet(
            source_cfg["sheet_ref"],
            source_cfg.get("worksheet_name"),
            source_cfg.get("service_account_path"),
        )
    raise ValueError(f"Unknown source type: {src_type}")


def _save_sheet(df: pd.DataFrame, source_cfg: dict) -> None:
    src_type = source_cfg["type"]
    if src_type == "local":
        target_path = source_cfg["path"]
        # write_local_file supports .csv and .xlsx; if input was .xls, save status to sibling .xlsx
        if Path(target_path).suffix.lower() == ".xls":
            target_path = str(Path(target_path).with_suffix(".xlsx"))
        write_local_file(
            df,
            target_path,
            sheet_name=source_cfg.get("sheet_name") or "Sheet1",
            mode="replace",
        )
    elif src_type == "gsheet":
        write_google_sheet(
            df,
            source_cfg["sheet_ref"],
            worksheet_name=source_cfg.get("worksheet_name") or "Sheet1",
            mode="replace",
            service_account_path=source_cfg.get("service_account_path"),
        )
    else:
        raise ValueError(f"Unknown source type: {src_type}")


def _find_phone_column(df: pd.DataFrame, configured: str | None) -> str:
    if configured and configured in df.columns:
        return configured
    candidates = ["phone", "mobile", "whatsapp", "phone_number", "contact", "number"]
    lower_map = {str(c).strip().lower(): c for c in df.columns}
    for key in candidates:
        if key in lower_map:
            return lower_map[key]
    raise ValueError(
        f"Phone column '{configured}' not found. Available columns: {list(df.columns)}"
    )


def process_campaign(config_path: str, dry_run: bool = False, limit: int = 0) -> None:
    cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    source_cfg = cfg["source"]
    send_cfg = cfg.get("sending", {})

    phone_col = None
    df = _load_sheet(source_cfg)
    if df.empty:
        print("[INFO] Sheet is empty. Nothing to send.")
        return

    phone_col = _find_phone_column(df, source_cfg.get("phone_column"))
    default_cc = str(
        send_cfg.get("default_country_code") or os.getenv("DEFAULT_COUNTRY_CODE", "91")
    )
    delay_seconds = float(send_cfg.get("delay_seconds", 0.5))
    dedupe_within_run = bool(send_cfg.get("dedupe_within_run", True))
    update_sheet = bool(send_cfg.get("update_sheet", True))

    # Ensure tracking columns exist
    for col in TRACKING_COLS:
        if col not in df.columns:
            df[col] = ""
        df[col] = df[col].fillna("").astype(str)

    # Track already-sent phone numbers so duplicates in the same sheet are skipped
    seen_phones: set[str] = set()
    for _, existing_row in df.iterrows():
        if str(existing_row.get("wa_status", "")).strip().lower() == "sent":
            p = normalize_phone(existing_row.get(phone_col), default_cc)
            if p:
                seen_phones.add(p)

    sent_count = 0
    skipped_count = 0
    failed_count = 0
    preview_count = 0
    modified = False

    print(
        f"[START] Loaded {len(df)} rows | phone_col='{phone_col}' | "
        f"mode={cfg.get('message_type', 'template')} | dry_run={dry_run}"
    )

    for idx, row_series in df.iterrows():
        current_status = str(row_series.get("wa_status", "")).strip().lower()
        if current_status == "sent":
            skipped_count += 1
            continue

        row_dict = row_series.to_dict()
        phone = normalize_phone(row_dict.get(phone_col), default_cc)

        if not phone:
            failed_count += 1
            if not dry_run:
                df.at[idx, "wa_status"] = "invalid_phone"
                df.at[idx, "wa_error"] = f"Invalid phone: {row_dict.get(phone_col)}"
                modified = True
            log_whatsapp_event(
                {
                    "row": int(idx) + 2,
                    "phone_raw": str(row_dict.get(phone_col, "")),
                    "status": "invalid_phone",
                    "dry_run": dry_run,
                }
            )
            print(f"  [SKIP] Row {int(idx) + 2}: invalid phone '{row_dict.get(phone_col)}'")
            continue

        if dedupe_within_run and phone in seen_phones:
            skipped_count += 1
            if not dry_run:
                df.at[idx, "wa_status"] = "skipped_duplicate"
                modified = True
            print(f"  [SKIP] Row {int(idx) + 2}: duplicate phone {phone}")
            continue

        if limit > 0 and (sent_count + preview_count) >= limit:
            print(f"[INFO] Reached --limit {limit}. Stopping.")
            break

        try:
            payload = build_payload(phone, row_dict, cfg)
        except Exception as exc:
            failed_count += 1
            if not dry_run:
                df.at[idx, "wa_status"] = "failed"
                df.at[idx, "wa_error"] = str(exc)
                modified = True
            print(f"  [FAIL] Row {int(idx) + 2} ({phone}): {exc}")
            continue

        if dry_run:
            preview_count += 1
            seen_phones.add(phone)
            print(f"\n  [DRY-RUN #{preview_count}] Row {int(idx) + 2} -> {phone}")
            if cfg.get("message_type", "template").lower() == "text":
                print(render_text_message(row_dict, cfg))
            else:
                tpl = payload["template"]
                params = [p["text"] for p in tpl["components"][0]["parameters"]] if tpl["components"] else []
                print(f"    template={tpl['name']} ({tpl['language']['code']}) | params={params}")
            continue

        ok, msg_id, err = send_whatsapp_message(
            to_phone=phone,
            payload=payload,
            max_retries=int(send_cfg.get("max_retries", 3)),
        )
        now_iso = datetime.now().isoformat(timespec="seconds")

        if ok:
            sent_count += 1
            seen_phones.add(phone)
            df.at[idx, "wa_status"] = "sent"
            df.at[idx, "wa_message_id"] = msg_id
            df.at[idx, "wa_sent_at"] = now_iso
            df.at[idx, "wa_error"] = ""
            modified = True
            print(f"  [SENT] Row {int(idx) + 2} -> {phone} (id={msg_id})")
        else:
            failed_count += 1
            df.at[idx, "wa_status"] = "failed"
            df.at[idx, "wa_sent_at"] = now_iso
            df.at[idx, "wa_error"] = err
            modified = True
            print(f"  [FAIL] Row {int(idx) + 2} -> {phone}: {err}")

        log_whatsapp_event(
            {
                "row": int(idx) + 2,
                "phone": phone,
                "status": "sent" if ok else "failed",
                "message_id": msg_id,
                "error": err,
                "dry_run": False,
            }
        )

        # Save progress periodically for very large sheets
        save_every = int(send_cfg.get("save_every", 25))
        if update_sheet and modified and save_every > 0 and (sent_count + failed_count) % save_every == 0:
            _save_sheet(df, source_cfg)
            modified = False

        if delay_seconds > 0:
            time.sleep(delay_seconds)

    if update_sheet and modified and not dry_run:
        _save_sheet(df, source_cfg)

    print(
        f"\n[DONE] dry_run={dry_run} | sent={sent_count} | previewed={preview_count} | "
        f"skipped={skipped_count} | failed={failed_count}"
    )


def check_connection() -> None:
    """Verify Meta WhatsApp Cloud API token and Phone Number ID without sending any message."""
    token = os.getenv("WHATSAPP_ACCESS_TOKEN", "").strip()
    phone_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    version = os.getenv("WHATSAPP_API_VERSION", "v21.0").strip()
    if not token or not phone_id:
        print("[FAIL] Missing WHATSAPP_ACCESS_TOKEN or WHATSAPP_PHONE_NUMBER_ID in .env")
        return
    url = f"https://graph.facebook.com/{version}/{phone_id}"
    resp = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=15)
    data = resp.json()
    if resp.status_code == 200:
        print(f"[OK] Connected! Display number: {data.get('display_phone_number')} | Verified name: {data.get('verified_name')}")
    else:
        err = data.get("error", {}).get("message") or resp.text[:300]
        print(f"[FAIL] HTTP {resp.status_code}: {err}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Send automated WhatsApp messages from Excel/CSV or Google Sheets."
    )
    parser.add_argument(
        "--config",
        default="whatsapp_config.json",
        help="Path to WhatsApp campaign JSON config",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify WhatsApp Cloud API token and Phone Number ID without sending",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview normalized phone numbers and messages without sending",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Max messages to send/preview in this run (0 = no limit)",
    )
    parser.add_argument(
        "--every-minutes",
        type=int,
        default=0,
        help="Repeat every N minutes to catch newly added rows (0 = run once)",
    )
    args = parser.parse_args()

    if args.check:
        check_connection()
        return

    process_campaign(args.config, dry_run=args.dry_run, limit=args.limit)

    if args.every_minutes > 0 and not args.dry_run:
        import schedule

        schedule.every(args.every_minutes).minutes.do(
            process_campaign,
            config_path=args.config,
            dry_run=False,
            limit=args.limit,
        )
        print(f"Scheduler active: checking sheet every {args.every_minutes} minute(s). Ctrl+C to stop.")
        while True:
            schedule.run_pending()
            time.sleep(1)


if __name__ == "__main__":
    main()

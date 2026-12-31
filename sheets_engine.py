"""
Core sheet-to-sheet data transfer engine for Automate Talk and Win.
Supports local CSV/Excel (.xlsx) files and Google Sheets (via gspread).
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

ROOT_DIR = Path(__file__).resolve().parent
LOGS_DIR = ROOT_DIR / "logs"
LOGS_FILE = LOGS_DIR / "transfers.jsonl"
DEFAULT_CREDS_PATH = os.getenv(
    "GOOGLE_SERVICE_ACCOUNT_JSON",
    str(ROOT_DIR / "credentials" / "service_account.json"),
)


# ── Google Sheets Client ──────────────────────────────────────────────────────

def _get_gspread_client(service_account_path: str | None = None):
    import gspread
    from google.oauth2.service_account import Credentials

    resolved = service_account_path or os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", DEFAULT_CREDS_PATH)
    creds_path = Path(resolved)
    if not creds_path.exists():
        raise FileNotFoundError(
            f"Google service account JSON not found at '{creds_path}'. "
            "Download it from Google Cloud Console and share your sheet with its client_email."
        )

    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_file(str(creds_path), scopes=scopes)
    return gspread.authorize(creds)


def _open_gsheet(client, sheet_ref: str):
    """Open a Google Sheet by URL or spreadsheet key."""
    ref = sheet_ref.strip()
    if ref.startswith("http://") or ref.startswith("https://"):
        return client.open_by_url(ref)
    return client.open_by_key(ref)


# ── Readers ───────────────────────────────────────────────────────────────────

def list_local_sheets(file_path: str) -> list[str]:
    path = Path(file_path)
    if path.suffix.lower() in {".xlsx", ".xlsm", ".xls"}:
        xl = pd.ExcelFile(path)
        return list(xl.sheet_names)
    return ["CSV"]


def read_local_file(file_path: str, sheet_name: str | None = None) -> pd.DataFrame:
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Source file not found: {path}")

    suffix = path.suffix.lower()
    if suffix == ".csv":
        return pd.read_csv(path)
    if suffix in {".xlsx", ".xlsm", ".xls"}:
        target_sheet = sheet_name if sheet_name and sheet_name != "CSV" else 0
        return pd.read_excel(path, sheet_name=target_sheet)
    raise ValueError(f"Unsupported file format '{suffix}'. Use .csv or .xlsx.")


def read_google_sheet(
    sheet_ref: str,
    worksheet_name: str | None = None,
    service_account_path: str | None = None,
) -> pd.DataFrame:
    client = _get_gspread_client(service_account_path)
    ss = _open_gsheet(client, sheet_ref)
    ws = ss.worksheet(worksheet_name) if worksheet_name else ss.sheet1
    records = ws.get_all_records()
    return pd.DataFrame(records)


def list_google_worksheets(
    sheet_ref: str,
    service_account_path: str | None = None,
) -> list[str]:
    client = _get_gspread_client(service_account_path)
    ss = _open_gsheet(client, sheet_ref)
    return [ws.title for ws in ss.worksheets()]


# ── Transforms ────────────────────────────────────────────────────────────────

def apply_transform(
    df: pd.DataFrame,
    selected_columns: list[str] | None = None,
    rename_map: dict[str, str] | None = None,
    filter_column: str | None = None,
    filter_operator: str | None = None,
    filter_value: str | None = None,
    dedupe_columns: list[str] | None = None,
) -> pd.DataFrame:
    result = df.copy()

    # Optional row filter
    if filter_column and filter_column in result.columns and filter_operator:
        col_series = result[filter_column]
        val = (filter_value or "").strip()
        if filter_operator == "not empty":
            result = result[col_series.notna() & (col_series.astype(str).str.strip() != "")]
        elif filter_operator == "equals":
            result = result[col_series.astype(str).str.strip().str.lower() == val.lower()]
        elif filter_operator == "contains":
            result = result[col_series.astype(str).str.contains(val, case=False, na=False)]
        elif filter_operator == "not equals":
            result = result[col_series.astype(str).str.strip().str.lower() != val.lower()]

    # Column selection
    if selected_columns:
        valid_cols = [c for c in selected_columns if c in result.columns]
        result = result[valid_cols]

    # Optional deduplication (before renaming so original column names match UI/job configs)
    if dedupe_columns:
        valid_dedupe = [c for c in dedupe_columns if c in result.columns]
        if valid_dedupe:
            result = result.drop_duplicates(subset=valid_dedupe, keep="last")

    # Column renaming / mapping
    if rename_map:
        clean_map = {k: v.strip() for k, v in rename_map.items() if v and v.strip() and k in result.columns}
        result = result.rename(columns=clean_map)

    return result.reset_index(drop=True)


# ── Writers ───────────────────────────────────────────────────────────────────

def write_local_file(
    df: pd.DataFrame,
    dest_path: str,
    sheet_name: str = "Sheet1",
    mode: str = "append",
) -> int:
    """Write DataFrame to local .csv or .xlsx. Returns rows written."""
    path = Path(dest_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    suffix = path.suffix.lower()

    if mode not in {"append", "replace"}:
        raise ValueError("mode must be 'append' or 'replace'")

    if suffix == ".csv":
        if mode == "append" and path.exists():
            existing = pd.read_csv(path)
            combined = pd.concat([existing, df], ignore_index=True)
        else:
            combined = df
        combined.to_csv(path, index=False)
        return len(df)

    if suffix == ".xlsx":
        target_sheet = sheet_name.strip() or "Sheet1"
        if mode == "append" and path.exists():
            try:
                existing = pd.read_excel(path, sheet_name=target_sheet)
                combined = pd.concat([existing, df], ignore_index=True)
            except ValueError:
                combined = df
            with pd.ExcelWriter(path, engine="openpyxl", mode="a", if_sheet_exists="replace") as writer:
                combined.to_excel(writer, sheet_name=target_sheet, index=False)
        elif path.exists() and mode == "replace":
            with pd.ExcelWriter(path, engine="openpyxl", mode="a", if_sheet_exists="replace") as writer:
                df.to_excel(writer, sheet_name=target_sheet, index=False)
        else:
            with pd.ExcelWriter(path, engine="openpyxl", mode="w") as writer:
                df.to_excel(writer, sheet_name=target_sheet, index=False)
        return len(df)

    raise ValueError(f"Unsupported destination format '{suffix}'. Use .csv or .xlsx.")


def write_google_sheet(
    df: pd.DataFrame,
    sheet_ref: str,
    worksheet_name: str = "Sheet1",
    mode: str = "append",
    service_account_path: str | None = None,
) -> int:
    """Write DataFrame to a Google Sheet worksheet. Returns rows written."""
    import gspread

    client = _get_gspread_client(service_account_path)
    ss = _open_gsheet(client, sheet_ref)

    try:
        ws = ss.worksheet(worksheet_name)
    except gspread.WorksheetNotFound:
        ws = ss.add_worksheet(title=worksheet_name, rows=max(len(df) + 10, 100), cols=max(len(df.columns) + 2, 10))

    clean_df = df.fillna("")
    rows = clean_df.astype(str).values.tolist()
    headers = list(clean_df.columns)

    if mode == "replace":
        ws.clear()
        ws.update(values=[headers] + rows, range_name="A1")
    elif mode == "append":
        existing_values = ws.get_all_values()
        if not existing_values:
            ws.update(values=[headers] + rows, range_name="A1")
        elif rows:
            ws.append_rows(rows, value_input_option="USER_ENTERED")
    else:
        raise ValueError("mode must be 'append' or 'replace'")

    return len(df)


# ── History Log ───────────────────────────────────────────────────────────────

def log_transfer(entry: dict[str, Any]) -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    record = {"timestamp": datetime.now().isoformat(timespec="seconds"), **entry}
    with open(LOGS_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


def read_transfer_logs(limit: int = 50) -> list[dict[str, Any]]:
    if not LOGS_FILE.exists():
        return []
    lines = LOGS_FILE.read_text(encoding="utf-8").splitlines()
    parsed = []
    for line in reversed(lines[-limit:]):
        try:
            parsed.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return parsed

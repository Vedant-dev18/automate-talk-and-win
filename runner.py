"""
CLI / Scheduled job runner for Automate Talk and Win.

Example:
    python runner.py --job job.json
    python runner.py --job job.json --every-minutes 15
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from dotenv import load_dotenv

from sheets_engine import (
    apply_transform,
    list_google_worksheets,
    list_local_sheets,
    log_transfer,
    read_google_sheet,
    read_local_file,
    write_google_sheet,
    write_local_file,
)

load_dotenv()


def check_job(job_path: str) -> None:
    """Validate source file and destination connection without writing any data."""
    cfg = json.loads(Path(job_path).read_text(encoding="utf-8"))
    src = cfg["source"]
    dst = cfg["destination"]

    if src["type"] == "local":
        sheets = list_local_sheets(src["path"])
        df = read_local_file(src["path"], src.get("sheet_name"))
        print(f"[OK] Source: {src['path']} | tabs={sheets} | rows={len(df)} cols={len(df.columns)}")
    elif src["type"] == "gsheet":
        tabs = list_google_worksheets(src["sheet_ref"], src.get("service_account_path"))
        print(f"[OK] Source Google Sheet reachable | tabs={tabs}")
    else:
        raise ValueError(f"Unknown source type: {src['type']}")

    if dst["type"] == "local":
        print(f"[OK] Destination local file: {dst['path']} (mode={dst.get('mode', 'append')})")
    elif dst["type"] == "gsheet":
        tabs = list_google_worksheets(dst["sheet_ref"], dst.get("service_account_path"))
        print(f"[OK] Destination Google Sheet reachable | tabs={tabs}")
    else:
        raise ValueError(f"Unknown destination type: {dst['type']}")


def run_job(job_path: str) -> None:
    cfg = json.loads(Path(job_path).read_text(encoding="utf-8"))
    src = cfg["source"]
    dst = cfg["destination"]
    xf = cfg.get("transform", {})

    if src["type"] == "local":
        df = read_local_file(src["path"], src.get("sheet_name"))
        src_label = f"{src['path']} [{src.get('sheet_name', 'default')}]"
    elif src["type"] == "gsheet":
        df = read_google_sheet(src["sheet_ref"], src.get("worksheet_name"), src.get("service_account_path"))
        src_label = f"gsheet:{src['sheet_ref']} [{src.get('worksheet_name', 'Sheet1')}]"
    else:
        raise ValueError(f"Unknown source type: {src['type']}")

    transformed = apply_transform(
        df,
        selected_columns=xf.get("selected_columns"),
        rename_map=xf.get("rename_map"),
        filter_column=xf.get("filter_column"),
        filter_operator=xf.get("filter_operator"),
        filter_value=xf.get("filter_value"),
        dedupe_columns=xf.get("dedupe_columns"),
    )

    mode = dst.get("mode", "append")
    if dst["type"] == "local":
        rows = write_local_file(transformed, dst["path"], dst.get("sheet_name", "Sheet1"), mode=mode)
        dst_label = f"{dst['path']} [{dst.get('sheet_name', 'Sheet1')}]"
    elif dst["type"] == "gsheet":
        rows = write_google_sheet(
            transformed,
            dst["sheet_ref"],
            dst.get("worksheet_name", "Sheet1"),
            mode=mode,
            service_account_path=dst.get("service_account_path"),
        )
        dst_label = f"gsheet:{dst['sheet_ref']} [{dst.get('worksheet_name', 'Sheet1')}]"
    else:
        raise ValueError(f"Unknown destination type: {dst['type']}")

    log_transfer(
        {
            "job": cfg.get("name", Path(job_path).name),
            "source": src_label,
            "destination": dst_label,
            "mode": mode,
            "rows_written": rows,
            "status": "success",
        }
    )
    print(f"[OK] Transferred {rows} rows: {src_label} -> {dst_label} ({mode})")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a direct sheet transfer job.")
    parser.add_argument("--job", required=True, help="Path to job JSON config")
    parser.add_argument("--check", action="store_true", help="Test source & destination connection without writing data")
    parser.add_argument("--every-minutes", type=int, default=0, help="Repeat every N minutes (0 = run once)")
    args = parser.parse_args()

    if args.check:
        check_job(args.job)
        return

    run_job(args.job)
    if args.every_minutes > 0:
        import schedule

        schedule.every(args.every_minutes).minutes.do(run_job, job_path=args.job)
        print(f"Scheduler active: running every {args.every_minutes} minute(s). Ctrl+C to stop.")
        while True:
            schedule.run_pending()
            time.sleep(1)


if __name__ == "__main__":
    main()

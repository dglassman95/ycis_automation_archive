import csv
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests


MB_TOKEN_URL = os.environ["MB_TOKEN_URL"]
MB_BASE_URL = os.environ["MB_BASE_URL"].rstrip("/")
MB_CLIENT_ID = os.environ["MB_CLIENT_ID"]
MB_CLIENT_SECRET = os.environ["MB_CLIENT_SECRET"]

MB_ACADEMIC_YEAR_NAME = os.environ.get("MB_ACADEMIC_YEAR_NAME", "").strip()

REPORT_ATTENDANCE_BACKUP_DIR = os.environ.get(
    "REPORT_ATTENDANCE_BACKUP_DIR",
    "config/report_attendance_status_backups",
)

REQUEST_TIMEOUT = 45
REQUEST_DELAY_SECONDS = float(os.environ.get("REQUEST_DELAY_SECONDS", "0.35"))
WRITE_DELAY_SECONDS = float(os.environ.get("WRITE_DELAY_SECONDS", "0.6"))
MAX_WRITE_WORKERS = int(os.environ.get("MAX_WRITE_WORKERS", "2"))
DRY_RUN = os.environ.get("DRY_RUN", "false").strip().lower() == "true"

BACKUP_DIR = Path(REPORT_ATTENDANCE_BACKUP_DIR)
LATEST_BACKUP_PATH = BACKUP_DIR / "latest.csv"
STATE_PATH = BACKUP_DIR / "state.csv"


def log(message: str) -> None:
    print(f"[report-attendance-restore] {message}", flush=True)


def utc_timestamp() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def request_with_retries(
    method: str,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    json: Optional[Dict[str, Any]] = None,
    max_attempts: int = 5,
    delay_seconds: Optional[float] = None,
) -> requests.Response:
    last_error = None

    for attempt in range(1, max_attempts + 1):
        try:
            response = requests.request(
                method,
                url,
                headers=headers,
                json=json,
                timeout=REQUEST_TIMEOUT,
            )

            if response.status_code == 429 or 500 <= response.status_code <= 599:
                wait_seconds = min(60, 2 ** attempt)
                log(
                    f"{method} {url} returned {response.status_code}. "
                    f"Retrying in {wait_seconds}s, attempt {attempt}/{max_attempts}."
                )
                time.sleep(wait_seconds)
                continue

            response.raise_for_status()

            if delay_seconds is None:
                time.sleep(REQUEST_DELAY_SECONDS)
            else:
                time.sleep(delay_seconds)

            return response

        except requests.RequestException as exc:
            last_error = exc
            wait_seconds = min(60, 2 ** attempt)
            log(
                f"{method} {url} failed: {exc}. "
                f"Retrying in {wait_seconds}s, attempt {attempt}/{max_attempts}."
            )
            time.sleep(wait_seconds)

    raise RuntimeError(
        f"Request failed after {max_attempts} attempts: {method} {url}. "
        f"Last error: {last_error}"
    )


def get_access_token() -> str:
    log("Getting ManageBac OAuth access token")

    response = request_with_retries(
        "POST",
        MB_TOKEN_URL,
        headers={"content-type": "application/json"},
        json={
            "grant_type": "client_credentials",
            "client_id": MB_CLIENT_ID,
            "client_secret": MB_CLIENT_SECRET,
        },
    )

    token = response.json().get("access_token")

    if not token:
        raise RuntimeError("ManageBac token response did not include access_token")

    return token


def mb_headers(access_token: str) -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }


def read_state() -> Dict[str, str]:
    if not STATE_PATH.exists():
        raise RuntimeError(f"State file not found: {STATE_PATH}")

    with open(STATE_PATH, newline="", encoding="utf-8-sig") as file:
        rows = list(csv.DictReader(file))

    if not rows:
        raise RuntimeError(f"State file is empty: {STATE_PATH}")

    return rows[-1]


def write_state(
    *,
    status: str,
    backup_file: str,
    prepare_run_timestamp_utc: str,
    restore_run_timestamp_utc: str,
    rows_backed_up: int,
    rows_converted: int,
    rows_restored: int,
) -> None:
    fieldnames = [
        "status",
        "academic_year",
        "backup_file",
        "latest_file",
        "prepare_run_timestamp_utc",
        "restore_run_timestamp_utc",
        "rows_backed_up",
        "rows_converted",
        "rows_restored",
        "dry_run",
    ]

    with open(STATE_PATH, "w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerow({
            "status": status,
            "academic_year": MB_ACADEMIC_YEAR_NAME,
            "backup_file": backup_file,
            "latest_file": str(LATEST_BACKUP_PATH),
            "prepare_run_timestamp_utc": prepare_run_timestamp_utc,
            "restore_run_timestamp_utc": restore_run_timestamp_utc,
            "rows_backed_up": rows_backed_up,
            "rows_converted": rows_converted,
            "rows_restored": rows_restored,
            "dry_run": str(DRY_RUN).lower(),
        })


def require_prepared_state() -> Dict[str, str]:
    state = read_state()
    status = state.get("status", "").strip().lower()

    if status != "prepared":
        raise RuntimeError(
            "Restore refused because report attendance state is not 'prepared'. "
            f"Current state: {state}"
        )

    return state


def read_latest_backup_rows() -> List[Dict[str, str]]:
    if not LATEST_BACKUP_PATH.exists():
        raise RuntimeError(f"Latest backup file not found: {LATEST_BACKUP_PATH}")

    with open(LATEST_BACKUP_PATH, newline="", encoding="utf-8-sig") as file:
        rows = list(csv.DictReader(file))

    log(f"Loaded {len(rows)} rows from {LATEST_BACKUP_PATH}")
    return rows


def parse_original_status_code(row: Dict[str, str]) -> int:
    raw_value = str(row.get("original_category_status", "")).strip()

    if raw_value == "":
        raise RuntimeError(f"Missing original_category_status for row: {row}")

    try:
        return int(float(raw_value))
    except ValueError:
        raise RuntimeError(f"Invalid original_category_status '{raw_value}' for row: {row}")


def set_homeroom_attendance_original(
    access_token: str,
    student_id: str,
    attendance_date: str,
    original_status_code: int,
    original_note: str,
) -> None:
    endpoint = f"/students/{student_id}/set_homeroom_attendance"

    request_with_retries(
        "PUT",
        f"{MB_BASE_URL}{endpoint}",
        headers={
            **mb_headers(access_token),
            "Content-Type": "application/json",
        },
        json={
            "date": attendance_date,
            "status": original_status_code,
            "notes": original_note or "",
        },
        delay_seconds=WRITE_DELAY_SECONDS,
    )


def restore_single_row(
    access_token: str,
    row: Dict[str, str],
) -> Dict[str, str]:
    student_id = str(row.get("student_id", "")).strip()
    attendance_date = str(row.get("date", "")).strip()
    original_note = str(row.get("original_note") or "")
    original_status_code = parse_original_status_code(row)

    if not student_id or not attendance_date:
        raise RuntimeError(f"Missing student_id or date for row: {row}")

    if str(row.get("restored", "")).strip().lower() == "true":
        log(f"Skipping already restored row: student_id={student_id}, date={attendance_date}")
        return row

    log(
        f"Restoring: student_id={student_id}, date={attendance_date}, "
        f"Present -> {row.get('original_status')} ({original_status_code})"
    )

    if not DRY_RUN:
        set_homeroom_attendance_original(
            access_token,
            student_id,
            attendance_date,
            original_status_code,
            original_note,
        )

    row["restored"] = "true"
    return row


def restore_rows(
    access_token: str,
    rows: List[Dict[str, str]],
) -> int:
    rows_to_restore = [
        row for row in rows
        if str(row.get("restored", "")).strip().lower() != "true"
    ]

    if not rows_to_restore:
        log("All backup rows are already marked as restored.")
        return 0

    log(
        f"Restoring {len(rows_to_restore)} rows "
        f"with MAX_WRITE_WORKERS={MAX_WRITE_WORKERS}"
    )

    restored_count = 0

    with ThreadPoolExecutor(max_workers=MAX_WRITE_WORKERS) as executor:
        futures = [
            executor.submit(restore_single_row, access_token, row)
            for row in rows_to_restore
        ]

        for future in as_completed(futures):
            future.result()
            restored_count += 1

            if restored_count % 25 == 0 or restored_count == len(rows_to_restore):
                log(f"Restored {restored_count}/{len(rows_to_restore)} attendance records")

    return restored_count


def write_restored_latest_backup(rows: List[Dict[str, str]]) -> None:
    if not rows:
        return

    fieldnames = list(rows[0].keys())

    if "restored" not in fieldnames:
        fieldnames.append("restored")

    with open(LATEST_BACKUP_PATH, "w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    log(f"Updated restored flags in {LATEST_BACKUP_PATH}")


def main() -> None:
    state = require_prepared_state()

    backup_file = state.get("backup_file", "").strip()
    prepare_run_timestamp_utc = (
        state.get("run_timestamp_utc")
        or state.get("prepare_run_timestamp_utc")
        or ""
    )

    rows_backed_up = int(state.get("rows_backed_up") or 0)
    rows_converted = int(state.get("rows_converted") or 0)

    log(f"Academic year: {MB_ACADEMIC_YEAR_NAME}")
    log(f"Restoring from latest backup: {LATEST_BACKUP_PATH}")
    log(f"Original backup file: {backup_file}")
    log(f"Dry run: {DRY_RUN}")
    log(f"Parallel PUT workers: {MAX_WRITE_WORKERS}")

    rows = read_latest_backup_rows()

    if not rows:
        log("Backup file has zero rows. Marking state as restored.")
        write_state(
            status="restored",
            backup_file=backup_file,
            prepare_run_timestamp_utc=prepare_run_timestamp_utc,
            restore_run_timestamp_utc=utc_timestamp(),
            rows_backed_up=rows_backed_up,
            rows_converted=rows_converted,
            rows_restored=0,
        )
        return

    access_token = get_access_token()
    restored_now = restore_rows(access_token, rows)

    write_restored_latest_backup(rows)

    total_restored = sum(
        1 for row in rows
        if str(row.get("restored", "")).strip().lower() == "true"
    )

    write_state(
        status="restored",
        backup_file=backup_file,
        prepare_run_timestamp_utc=prepare_run_timestamp_utc,
        restore_run_timestamp_utc=utc_timestamp(),
        rows_backed_up=rows_backed_up,
        rows_converted=rows_converted,
        rows_restored=total_restored,
    )

    log(
        f"Report attendance restore completed. "
        f"Restored {restored_now} rows in this run; "
        f"{total_restored}/{len(rows)} rows marked restored."
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        log(f"ERROR: {exc}")
        sys.exit(1)

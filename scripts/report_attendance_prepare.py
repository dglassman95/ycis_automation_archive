import csv
import os
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests


MB_TOKEN_URL = os.environ["MB_TOKEN_URL"]
MB_BASE_URL = os.environ["MB_BASE_URL"].rstrip("/")
MB_CLIENT_ID = os.environ["MB_CLIENT_ID"]
MB_CLIENT_SECRET = os.environ["MB_CLIENT_SECRET"]

MB_ACADEMIC_YEAR_NAME = os.environ.get("MB_ACADEMIC_YEAR_NAME", "").strip()
ACADEMIC_YEAR_START_DATE = os.environ.get("ACADEMIC_YEAR_START_DATE", "").strip()

REPORT_ATTENDANCE_BACKUP_DIR = os.environ.get(
    "REPORT_ATTENDANCE_BACKUP_DIR",
    "config/report_attendance_status_backups",
)

REPORT_ATTENDANCE_PREPARE_MODE = os.environ.get(
    "REPORT_ATTENDANCE_PREPARE_MODE",
    "backup_only",
).strip().lower()

REQUEST_TIMEOUT = 45
PER_PAGE = 100
SECONDARY_GRADES = {7, 8, 9, 10, 11, 12, 13}
TARGET_STATUSES = {"School Activity", "Not Scheduled"}
PRESENT_STATUS_CODE = 1
SHANGHAI_TZ = timezone(timedelta(hours=8))

REQUEST_DELAY_SECONDS = float(os.environ.get("REQUEST_DELAY_SECONDS", "0.35"))
WRITE_DELAY_SECONDS = float(os.environ.get("WRITE_DELAY_SECONDS", "0.6"))
MAX_WORKERS = int(os.environ.get("MAX_WORKERS", "5"))
MAX_WRITE_WORKERS = int(os.environ.get("MAX_WRITE_WORKERS", "2"))
DRY_RUN = os.environ.get("DRY_RUN", "false").strip().lower() == "true"

BACKUP_DIR = Path(REPORT_ATTENDANCE_BACKUP_DIR)
LATEST_BACKUP_PATH = BACKUP_DIR / "latest.csv"
STATE_PATH = BACKUP_DIR / "state.csv"


def log(message: str) -> None:
    print(f"[report-attendance-prepare] {message}", flush=True)


def parse_date(value: str) -> date:
    if not value:
        raise RuntimeError(
            "ACADEMIC_YEAR_START_DATE is blank. "
            "Set it as a GitHub Actions repository variable, for example 2025-08-01."
        )
    return datetime.strptime(value, "%Y-%m-%d").date()


def today_shanghai() -> date:
    return datetime.now(SHANGHAI_TZ).date()


def utc_timestamp() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def safe_timestamp_for_filename(timestamp: str) -> str:
    return timestamp.replace(":", "").replace("-", "").replace("Z", "Z")


def request_with_retries(
    method: str,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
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
                params=params,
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


def get_paginated(
    access_token: str,
    endpoint: str,
    root_key: str,
    params: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    params = dict(params or {})
    params.setdefault("per_page", PER_PAGE)

    items: List[Dict[str, Any]] = []
    page = 1

    while True:
        params["page"] = page
        log(f"GET {endpoint}, page {page}")

        response = request_with_retries(
            "GET",
            f"{MB_BASE_URL}{endpoint}",
            headers=mb_headers(access_token),
            params=params,
        )

        payload = response.json()
        page_items = payload.get(root_key, [])

        if not isinstance(page_items, list):
            raise RuntimeError(f"Expected {root_key} to be a list from {endpoint}")

        items.extend(page_items)

        total_pages = int(payload.get("meta", {}).get("total_pages") or 1)

        if page >= total_pages:
            break

        page += 1

    log(f"Fetched {len(items)} records from {endpoint}")
    return items


def date_range(start_date: date, end_date: date) -> List[date]:
    dates = []
    current = start_date

    while current <= end_date:
        dates.append(current)
        current += timedelta(days=1)

    return dates


def read_state() -> Dict[str, str]:
    if not STATE_PATH.exists():
        return {}

    with open(STATE_PATH, newline="", encoding="utf-8-sig") as file:
        rows = list(csv.DictReader(file))

    if not rows:
        return {}

    return rows[-1]


def write_state(
    *,
    status: str,
    backup_file: str,
    run_timestamp_utc: str,
    rows_backed_up: int,
    rows_converted: int,
) -> None:
    fieldnames = [
        "status",
        "academic_year",
        "backup_file",
        "latest_file",
        "run_timestamp_utc",
        "rows_backed_up",
        "rows_converted",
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
            "run_timestamp_utc": run_timestamp_utc,
            "rows_backed_up": rows_backed_up,
            "rows_converted": rows_converted,
            "dry_run": str(DRY_RUN).lower(),
        })


def guard_backup_phase() -> None:
    state = read_state()
    status = state.get("status", "").strip().lower()

    if status in {"prepared", "preparing"}:
        raise RuntimeError(
            "A report attendance backup is already marked as prepared/preparing. "
            "Run the restore workflow first before preparing again. "
            f"Current state: {state}"
        )


def require_writeback_ready_state() -> Dict[str, str]:
    state = read_state()
    status = state.get("status", "").strip().lower()

    if status != "prepared":
        raise RuntimeError(
            "Writeback refused because report attendance state is not 'prepared'. "
            "Run the backup phase first. "
            f"Current state: {state}"
        )

    return state


def get_active_secondary_year_groups(access_token: str) -> List[Dict[str, Any]]:
    year_groups = get_paginated(access_token, "/year-groups", "year_groups")

    active_secondary = []

    for year_group in year_groups:
        if year_group.get("archived"):
            continue

        try:
            grade_number = int(year_group.get("grade_number"))
        except (TypeError, ValueError):
            continue

        if grade_number not in SECONDARY_GRADES:
            continue

        active_secondary.append(year_group)

    active_secondary.sort(key=lambda item: int(item.get("grade_number") or 0))

    log(
        "Active secondary year groups: "
        + ", ".join(
            f"Year {yg.get('grade_number')} ({yg.get('id')})"
            for yg in active_secondary
        )
    )

    return active_secondary


def get_homeroom_attendance_for_date(
    access_token: str,
    year_group_id: int,
    attendance_date: date,
) -> List[Dict[str, Any]]:
    endpoint = f"/year-groups/{year_group_id}/homeroom/attendance/date/{attendance_date.isoformat()}"

    response = request_with_retries(
        "GET",
        f"{MB_BASE_URL}{endpoint}",
        headers=mb_headers(access_token),
    )

    payload = response.json()
    students = payload.get("students", [])

    if not isinstance(students, list):
        raise RuntimeError(f"Expected students list from {endpoint}")

    return students


def collect_rows_for_year_group_date(
    access_token: str,
    year_group: Dict[str, Any],
    attendance_date: date,
    run_timestamp_utc: str,
) -> List[Dict[str, Any]]:
    year_group_id = int(year_group["id"])
    year_group_name = str(year_group.get("name", "")).strip()
    grade_number = int(year_group.get("grade_number"))

    students = get_homeroom_attendance_for_date(
        access_token,
        year_group_id,
        attendance_date,
    )

    rows = []

    for student in students:
        attendance = student.get("attendance") or {}
        original_status = str(attendance.get("status") or "").strip()

        if original_status not in TARGET_STATUSES:
            continue

        category = attendance.get("category") or {}
        original_category_status = category.get("status")

        student_id = str(student.get("id", "")).strip()
        if not student_id:
            continue

        rows.append({
            "run_timestamp_utc": run_timestamp_utc,
            "academic_year": MB_ACADEMIC_YEAR_NAME,
            "date": attendance_date.isoformat(),
            "year_group_id": year_group_id,
            "year_group_name": year_group_name,
            "grade_number": grade_number,
            "student_id": student_id,
            "original_status": original_status,
            "original_category_status": original_category_status,
            "original_note": attendance.get("note") or "",
            "replacement_status": "Present",
            "replacement_category_status": PRESENT_STATUS_CODE,
            "converted": "false",
        })

    return rows


def collect_target_attendance_rows(
    access_token: str,
    year_groups: List[Dict[str, Any]],
    start_date: date,
    end_date: date,
    run_timestamp_utc: str,
) -> List[Dict[str, Any]]:
    all_dates = date_range(start_date, end_date)
    tasks: List[Tuple[Dict[str, Any], date]] = [
        (year_group, attendance_date)
        for year_group in year_groups
        for attendance_date in all_dates
    ]

    log(
        f"Scanning {len(tasks)} year-group/date combinations "
        f"with MAX_WORKERS={MAX_WORKERS}"
    )

    backup_rows: List[Dict[str, Any]] = []
    completed = 0

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        future_to_task = {
            executor.submit(
                collect_rows_for_year_group_date,
                access_token,
                year_group,
                attendance_date,
                run_timestamp_utc,
            ): (year_group, attendance_date)
            for year_group, attendance_date in tasks
        }

        for future in as_completed(future_to_task):
            year_group, attendance_date = future_to_task[future]
            completed += 1

            try:
                rows = future.result()
            except Exception as exc:
                raise RuntimeError(
                    f"Failed while checking Year {year_group.get('grade_number')} "
                    f"year_group_id={year_group.get('id')} "
                    f"date={attendance_date.isoformat()}: {exc}"
                ) from exc

            backup_rows.extend(rows)

            if completed % 25 == 0 or rows:
                log(
                    f"Completed {completed}/{len(tasks)} checks. "
                    f"Found {len(backup_rows)} target records so far."
                )

    backup_rows.sort(
        key=lambda row: (
            int(row["grade_number"]),
            str(row["date"]),
            str(row["student_id"]),
        )
    )

    log(f"Found {len(backup_rows)} attendance records to convert")
    return backup_rows


def backup_fieldnames() -> List[str]:
    return [
        "run_timestamp_utc",
        "academic_year",
        "date",
        "year_group_id",
        "year_group_name",
        "grade_number",
        "student_id",
        "original_status",
        "original_category_status",
        "original_note",
        "replacement_status",
        "replacement_category_status",
        "converted",
    ]


def write_backup_csv(path: Path, rows: List[Dict[str, Any]]) -> None:
    fieldnames = backup_fieldnames()

    with open(path, "w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    log(f"Wrote backup CSV: {path}")


def load_latest_backup_rows() -> List[Dict[str, Any]]:
    if not LATEST_BACKUP_PATH.exists():
        raise RuntimeError(f"Latest backup file does not exist: {LATEST_BACKUP_PATH}")

    with open(LATEST_BACKUP_PATH, newline="", encoding="utf-8-sig") as file:
        rows = list(csv.DictReader(file))

    log(f"Loaded {len(rows)} rows from latest backup: {LATEST_BACKUP_PATH}")
    return rows


def set_homeroom_attendance_present(
    access_token: str,
    student_id: str,
    attendance_date: str,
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
            "status": PRESENT_STATUS_CODE,
            "notes": original_note or "",
        },
        delay_seconds=WRITE_DELAY_SECONDS,
    )


def convert_single_row_to_present(
    access_token: str,
    row: Dict[str, Any],
) -> Dict[str, Any]:
    student_id = str(row["student_id"])
    attendance_date = str(row["date"])
    original_note = str(row.get("original_note") or "")

    if str(row.get("converted", "")).strip().lower() == "true":
        log(f"Skipping already converted row: student_id={student_id}, date={attendance_date}")
        return row

    log(
        f"Converting: student_id={student_id}, date={attendance_date}, "
        f"{row.get('original_status')} -> Present"
    )

    if not DRY_RUN:
        set_homeroom_attendance_present(
            access_token,
            student_id,
            attendance_date,
            original_note,
        )

    row["converted"] = "true"
    return row


def convert_rows_to_present(
    access_token: str,
    rows: List[Dict[str, Any]],
) -> int:
    converted_count = 0

    rows_to_convert = [
        row for row in rows
        if str(row.get("converted", "")).strip().lower() != "true"
    ]

    if not rows_to_convert:
        log("All backup rows are already marked as converted.")
        return 0

    log(
        f"Converting {len(rows_to_convert)} rows to Present "
        f"with MAX_WRITE_WORKERS={MAX_WRITE_WORKERS}"
    )

    with ThreadPoolExecutor(max_workers=MAX_WRITE_WORKERS) as executor:
        futures = [
            executor.submit(convert_single_row_to_present, access_token, row)
            for row in rows_to_convert
        ]

        for future in as_completed(futures):
            future.result()
            converted_count += 1

            if converted_count % 25 == 0 or converted_count == len(rows_to_convert):
                log(f"Converted {converted_count}/{len(rows_to_convert)} attendance records")

    return converted_count


def backup_only_phase(access_token: str) -> None:
    guard_backup_phase()

    run_timestamp_utc = utc_timestamp()
    backup_filename = f"report_attendance_status_backup_{safe_timestamp_for_filename(run_timestamp_utc)}.csv"
    dated_backup_path = BACKUP_DIR / backup_filename

    start_date = parse_date(ACADEMIC_YEAR_START_DATE)
    end_date = today_shanghai()

    if start_date > end_date:
        raise RuntimeError(
            f"ACADEMIC_YEAR_START_DATE {start_date} is after today's Shanghai date {end_date}"
        )

    log(f"Academic year: {MB_ACADEMIC_YEAR_NAME}")
    log(f"Attendance window: {start_date.isoformat()} to {end_date.isoformat()}")
    log(f"Parallel GET workers: {MAX_WORKERS}")

    year_groups = get_active_secondary_year_groups(access_token)

    if not year_groups:
        raise RuntimeError("No active secondary year groups found. Refusing to continue.")

    rows = collect_target_attendance_rows(
        access_token,
        year_groups,
        start_date,
        end_date,
        run_timestamp_utc,
    )

    write_backup_csv(dated_backup_path, rows)
    shutil.copyfile(dated_backup_path, LATEST_BACKUP_PATH)

    log(f"Updated latest backup CSV: {LATEST_BACKUP_PATH}")

    write_state(
        status="prepared",
        backup_file=str(dated_backup_path),
        run_timestamp_utc=run_timestamp_utc,
        rows_backed_up=len(rows),
        rows_converted=0,
    )

    log(f"Backup-only phase completed. Backed up {len(rows)} attendance records.")


def writeback_only_phase(access_token: str) -> None:
    state = require_writeback_ready_state()

    rows = load_latest_backup_rows()

    if not rows:
        log("No rows found in latest backup. Nothing to convert.")

        write_state(
            status="prepared",
            backup_file=state.get("backup_file", str(LATEST_BACKUP_PATH)),
            run_timestamp_utc=state.get("run_timestamp_utc", utc_timestamp()),
            rows_backed_up=0,
            rows_converted=0,
        )
        return

    converted_now = convert_rows_to_present(access_token, rows)

    write_backup_csv(LATEST_BACKUP_PATH, rows)

    total_converted = sum(
        1 for row in rows
        if str(row.get("converted", "")).strip().lower() == "true"
    )

    write_state(
        status="prepared",
        backup_file=state.get("backup_file", str(LATEST_BACKUP_PATH)),
        run_timestamp_utc=state.get("run_timestamp_utc", utc_timestamp()),
        rows_backed_up=len(rows),
        rows_converted=total_converted,
    )

    log(
        f"Writeback-only phase completed. "
        f"Converted {converted_now} rows in this run; "
        f"{total_converted}/{len(rows)} rows marked converted."
    )


def main() -> None:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)

    log(f"Prepare mode: {REPORT_ATTENDANCE_PREPARE_MODE}")
    log(f"Dry run: {DRY_RUN}")

    access_token = get_access_token()

    if REPORT_ATTENDANCE_PREPARE_MODE == "backup_only":
        backup_only_phase(access_token)
    elif REPORT_ATTENDANCE_PREPARE_MODE == "writeback_only":
        writeback_only_phase(access_token)
    else:
        raise RuntimeError(
            f"Unsupported REPORT_ATTENDANCE_PREPARE_MODE: {REPORT_ATTENDANCE_PREPARE_MODE}. "
            "Use backup_only or writeback_only."
        )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        log(f"ERROR: {exc}")
        sys.exit(1)

import csv
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import requests


MB_TOKEN_URL = os.environ["MB_TOKEN_URL"]
MB_BASE_URL = os.environ["MB_BASE_URL"].rstrip("/")
MB_CLIENT_ID = os.environ["MB_CLIENT_ID"]
MB_CLIENT_SECRET = os.environ["MB_CLIENT_SECRET"]

PA_ATTENDANCE_EXCUSAL_CALLBACK_URL = os.environ.get(
    "PA_ATTENDANCE_EXCUSAL_CALLBACK_URL",
    "",
).strip()

CLASS_ENROLLMENTS_CSV_PATH = os.environ.get(
    "CLASS_ENROLLMENTS_CSV_PATH",
    "config/class_enrollments.csv",
)

TIMETABLES_CSV_PATH = os.environ.get(
    "TIMETABLES_CSV_PATH",
    "config/timetables.csv",
)

ATTENDANCE_EXCUSAL_LOG_PATH = os.environ.get(
    "ATTENDANCE_EXCUSAL_LOG_PATH",
    "config/attendance_excusal_log.csv",
)

REQUEST_TIMEOUT = 60
STATUS_EXCUSED = 16


def log(message: str) -> None:
    print(f"[attendance-excusal-mb-writeback] {message}", flush=True)


def attendance_base_url() -> str:
    if MB_BASE_URL.endswith("/v2p2"):
        return MB_BASE_URL
    if MB_BASE_URL.endswith("/v2"):
        return MB_BASE_URL[:-3] + "/v2p2"
    return MB_BASE_URL.rstrip("/") + "/v2p2"


def get_access_token() -> str:
    response = requests.post(
        MB_TOKEN_URL,
        headers={"content-type": "application/json"},
        json={
            "grant_type": "client_credentials",
            "client_id": MB_CLIENT_ID,
            "client_secret": MB_CLIENT_SECRET,
        },
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()

    token = response.json().get("access_token")
    if not token:
        raise RuntimeError("ManageBac token response did not include access_token")

    return token


def mb_headers(access_token: str) -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "*/*",
    }


def normalize_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def normalize_id(value: Any) -> str:
    text = normalize_text(value)
    if text.endswith(".0"):
        text = text[:-2]
    return text


def normalize_int(value: Any) -> Optional[int]:
    text = normalize_text(value)
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def normalize_date(value: Any) -> str:
    text = normalize_text(value)
    if not text:
        return ""

    if "T" in text:
        return text.split("T", 1)[0]

    return text[:10]


def normalize_bool(value: Any) -> bool:
    text = normalize_text(value).lower()
    return text in {"true", "1", "yes", "y"}


def is_all_day_value(value: Any) -> bool:
    return normalize_text(value).lower() == "all day"


def load_excusal_rows() -> List[Dict[str, Any]]:
    raw = os.environ.get("EXCUSAL_ROWS_JSON", "[]")

    try:
        rows = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Could not parse EXCUSAL_ROWS_JSON: {exc}") from exc

    if not isinstance(rows, list):
        raise RuntimeError("EXCUSAL_ROWS_JSON must be a list of objects")

    cleaned = []

    for row in rows:
        if not isinstance(row, dict):
            continue

        period = normalize_text(row.get("period") or row.get("crf61_period"))

        if period.lower() == "homeroom":
            continue

        cleaned.append({
            "sp_item_id": normalize_id(row.get("sp_item_id") or row.get("crf61_id")),
            "dataverse_row_id": normalize_text(
                row.get("dataverse_row_id")
                or row.get("crf61_attendanceexcusalsv2_2id")
            ),
            "student_id_mb": normalize_id(
                row.get("student_id_mb")
                or row.get("crf61_student_id_mb")
            ),
            "student_name": normalize_text(
                row.get("student_name")
                or row.get("crf61_student_name")
            ),
            "date": normalize_date(row.get("date") or row.get("crf61_date")),
            "period": period,
            "period_mb": normalize_text(
                row.get("period_mb")
                or row.get("crf61_periodmb")
            ),
            "rotation_day": normalize_int(
                row.get("rotation_day")
                or row.get("crf61_rotationday")
            ),
            "reason_for_absence": normalize_text(
                row.get("reason_for_absence")
                or row.get("crf61_reasonforabsence")
            ),
            "uniq_key": normalize_text(
                row.get("uniq_key")
                or row.get("crf61_uniq_key")
            ),
        })

    log(f"Loaded {len(cleaned)} excusal rows after omitting Homeroom")
    return cleaned


def load_enrollments() -> Dict[str, List[int]]:
    df = pd.read_csv(CLASS_ENROLLMENTS_CSV_PATH, dtype=str).fillna("")

    required = {"student_id_mb", "class_id_mb"}
    missing = required - set(df.columns)
    if missing:
        raise RuntimeError(f"Missing columns in {CLASS_ENROLLMENTS_CSV_PATH}: {sorted(missing)}")

    student_to_classes: Dict[str, List[int]] = defaultdict(list)

    for _, row in df.iterrows():
        student_id = normalize_id(row.get("student_id_mb"))
        class_id = normalize_int(row.get("class_id_mb"))

        if student_id and class_id is not None:
            student_to_classes[student_id].append(class_id)

    log(f"Loaded enrollments for {len(student_to_classes)} students")
    return student_to_classes


def load_timetables() -> Tuple[
    Dict[Tuple[int, int], List[Dict[str, Any]]],
    Dict[Tuple[int, int, int], List[Dict[str, Any]]],
]:
    df = pd.read_csv(TIMETABLES_CSV_PATH, dtype=str).fillna("")

    required = {"class_id", "slot_day", "slot_period", "slot_enabled"}
    missing = required - set(df.columns)
    if missing:
        raise RuntimeError(f"Missing columns in {TIMETABLES_CSV_PATH}: {sorted(missing)}")

    by_class_day: Dict[Tuple[int, int], List[Dict[str, Any]]] = defaultdict(list)
    by_class_day_period: Dict[Tuple[int, int, int], List[Dict[str, Any]]] = defaultdict(list)

    for _, row in df.iterrows():
        if not normalize_bool(row.get("slot_enabled")):
            continue

        class_id = normalize_int(row.get("class_id"))
        slot_day = normalize_int(row.get("slot_day"))
        slot_period = normalize_int(row.get("slot_period"))

        if class_id is None or slot_day is None or slot_period is None:
            continue

        item = {
            "class_id": class_id,
            "slot_day": slot_day,
            "slot_period": slot_period,
            "mb_period": slot_period + 1,
            "class_name": normalize_text(row.get("class_name")),
        }

        by_class_day[(class_id, slot_day)].append(item)
        by_class_day_period[(class_id, slot_day, slot_period)].append(item)

    log(f"Loaded timetable keys: {len(by_class_day)} class/day combinations")
    return by_class_day, by_class_day_period


def build_homeroom_records(
    excusal_rows: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:

    records_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for row in excusal_rows:
        if not is_all_day_value(row.get("period_mb")) and not is_all_day_value(row.get("period")):
            continue

        student_id = row["student_id_mb"]
        date = row["date"]

        if not student_id or not date:
            continue

        dedupe_key = (student_id, date)

        records_by_key[dedupe_key] = {
            "sp_item_id": row["sp_item_id"],
            "dataverse_row_id": row["dataverse_row_id"],
            "uniq_key": row["uniq_key"],
            "student_id": int(student_id),
            "student_id_mb": student_id,
            "student_name": row["student_name"],
            "class_id": "",
            "class_name": "Homeroom",
            "date": date,
            "slot_day": row["rotation_day"],
            "slot_period": "",
            "period": "Homeroom",
            "status": STATUS_EXCUSED,
            "notes": row["reason_for_absence"],
        }

    records = list(records_by_key.values())

    log(f"Built {len(records)} unique homeroom attendance records from All Day excusals")
    return records


def build_attendance_records(
    excusal_rows: List[Dict[str, Any]],
    student_to_classes: Dict[str, List[int]],
    timetable_by_class_day: Dict[Tuple[int, int], List[Dict[str, Any]]],
    timetable_by_class_day_period: Dict[Tuple[int, int, int], List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:

    records_by_key: Dict[Tuple[str, int, str, int], Dict[str, Any]] = {}
    skipped_no_enrollment = 0
    skipped_no_timetable_match = 0

    for row in excusal_rows:
        student_id = row["student_id_mb"]
        date = row["date"]
        rotation_day = row["rotation_day"]
        period_mb_raw = row["period_mb"]
        reason = row["reason_for_absence"]

        if not student_id or not date or rotation_day is None:
            skipped_no_timetable_match += 1
            continue

        class_ids = student_to_classes.get(student_id, [])

        if not class_ids:
            skipped_no_enrollment += 1
            continue

        is_all_day = is_all_day_value(period_mb_raw)
        target_slot_period = None if is_all_day else normalize_int(period_mb_raw)

        matched_slots = []

        for class_id in class_ids:
            if is_all_day:
                matched_slots.extend(
                    timetable_by_class_day.get((class_id, rotation_day), [])
                )
            else:
                if target_slot_period is None:
                    continue

                matched_slots.extend(
                    timetable_by_class_day_period.get(
                        (class_id, rotation_day, target_slot_period),
                        []
                    )
                )

        if not matched_slots:
            skipped_no_timetable_match += 1
            continue

        for slot in matched_slots:
            class_id = int(slot["class_id"])
            mb_period = int(slot["mb_period"])

            dedupe_key = (
                student_id,
                class_id,
                date,
                mb_period,
            )

            records_by_key[dedupe_key] = {
                "sp_item_id": row["sp_item_id"],
                "dataverse_row_id": row["dataverse_row_id"],
                "uniq_key": row["uniq_key"],
                "student_id": int(student_id),
                "student_id_mb": student_id,
                "student_name": row["student_name"],
                "class_id": class_id,
                "class_name": slot.get("class_name", ""),
                "date": date,
                "slot_day": rotation_day,
                "slot_period": int(slot["slot_period"]),
                "period": mb_period,
                "status": STATUS_EXCUSED,
                "notes": reason,
            }

    records = list(records_by_key.values())

    log(f"Built {len(records)} unique MB class attendance records")
    log(f"Skipped rows with no enrollment match: {skipped_no_enrollment}")
    log(f"Skipped rows with no timetable match: {skipped_no_timetable_match}")

    return records


def put_homeroom_attendance(
    access_token: str,
    record: Dict[str, Any],
) -> None:
    student_id = record["student_id"]
    url = f"{attendance_base_url()}/students/{student_id}/set_homeroom_attendance"

    payload = {
        "date": record["date"],
        "status": record["status"],
        "notes": record["notes"],
    }

    log(
        "PUT homeroom attendance "
        f"student_id={student_id}, date={record['date']}, status={record['status']}"
    )

    response = requests.put(
        url,
        headers=mb_headers(access_token),
        json=payload,
        timeout=REQUEST_TIMEOUT,
    )

    if not response.ok:
        log(
            "FAILED homeroom "
            f"student_id={student_id}, status={response.status_code}, "
            f"body={response.text[:2000]}"
        )
        response.raise_for_status()


def put_attendance_batch(
    access_token: str,
    class_id: int,
    records: List[Dict[str, Any]],
) -> None:
    url = f"{attendance_base_url()}/classes/{class_id}/attendance"

    payload = {
        "attendances": [
            {
                "student_id": record["student_id"],
                "date": record["date"],
                "period": record["period"],
                "status": record["status"],
                "notes": record["notes"],
            }
            for record in records
        ]
    }

    log(f"PUT attendance for class_id={class_id} with {len(records)} records")

    response = requests.put(
        url,
        headers=mb_headers(access_token),
        json=payload,
        timeout=REQUEST_TIMEOUT,
    )

    if not response.ok:
        log(f"FAILED class_id={class_id}, status={response.status_code}, body={response.text[:2000]}")
        response.raise_for_status()


def append_attendance_log(successful_records: List[Dict[str, Any]]) -> None:
    if not successful_records:
        log("No successful records to append to attendance excusal log")
        return

    path = Path(ATTENDANCE_EXCUSAL_LOG_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)

    fieldnames = [
        "sp_item_id",
        "dataverse_row_id",
        "uniq_key",
        "student_id_mb",
        "student_name",
        "class_id_mb",
        "class_name",
        "date",
        "slot_day",
        "slot_period",
        "period",
        "status",
        "notes",
        "logged_at_utc",
    ]

    existing_keys = set()

    if path.exists() and path.stat().st_size > 0:
        with path.open("r", encoding="utf-8-sig", newline="") as file:
            reader = csv.DictReader(file)
            for row in reader:
                key = (
                    normalize_id(row.get("student_id_mb")),
                    normalize_id(row.get("class_id_mb")),
                    normalize_text(row.get("date")),
                    normalize_text(row.get("period")),
                )
                existing_keys.add(key)

    logged_at = datetime.now(timezone.utc).isoformat()

    rows_to_write = []

    for record in successful_records:
        key = (
            normalize_id(record.get("student_id_mb")),
            normalize_id(record.get("class_id")),
            normalize_text(record.get("date")),
            normalize_text(record.get("period")),
        )

        if key in existing_keys:
            continue

        rows_to_write.append({
            "sp_item_id": record.get("sp_item_id", ""),
            "dataverse_row_id": record.get("dataverse_row_id", ""),
            "uniq_key": record.get("uniq_key", ""),
            "student_id_mb": record.get("student_id_mb", ""),
            "student_name": record.get("student_name", ""),
            "class_id_mb": record.get("class_id", ""),
            "class_name": record.get("class_name", ""),
            "date": record.get("date", ""),
            "slot_day": record.get("slot_day", ""),
            "slot_period": record.get("slot_period", ""),
            "period": record.get("period", ""),
            "status": record.get("status", STATUS_EXCUSED),
            "notes": record.get("notes", ""),
            "logged_at_utc": logged_at,
        })

    write_header = not path.exists() or path.stat().st_size == 0

    with path.open("a", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)

        if write_header:
            writer.writeheader()

        writer.writerows(rows_to_write)

    log(f"Appended {len(rows_to_write)} new rows to {ATTENDANCE_EXCUSAL_LOG_PATH}")


def post_callback(successful_records: List[Dict[str, Any]]) -> None:
    if not PA_ATTENDANCE_EXCUSAL_CALLBACK_URL:
        log("No PA_ATTENDANCE_EXCUSAL_CALLBACK_URL configured. Skipping callback.")
        return

    successful_sp_item_ids = sorted({
        normalize_id(record.get("sp_item_id"))
        for record in successful_records
        if normalize_id(record.get("sp_item_id"))
    })

    successful_dataverse_row_ids = sorted({
        normalize_text(record.get("dataverse_row_id"))
        for record in successful_records
        if normalize_text(record.get("dataverse_row_id"))
    })

    payload = {
        "run_timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "counts": {
            "successful_attendance_records": len(successful_records),
            "successful_sp_item_ids": len(successful_sp_item_ids),
            "successful_dataverse_row_ids": len(successful_dataverse_row_ids),
        },
        "successful_sp_item_ids": successful_sp_item_ids,
        "successful_dataverse_row_ids": successful_dataverse_row_ids,
    }

    log(
        "Posting PA callback "
        f"({len(successful_sp_item_ids)} SP IDs, "
        f"{len(successful_dataverse_row_ids)} Dataverse row IDs)"
    )

    response = requests.post(
        PA_ATTENDANCE_EXCUSAL_CALLBACK_URL,
        json=payload,
        timeout=REQUEST_TIMEOUT,
    )

    response.raise_for_status()

    log("PA callback completed successfully")


def main() -> None:
    excusal_rows = load_excusal_rows()

    if not excusal_rows:
        log("No excusal rows received. Nothing to do.")
        return

    student_to_classes = load_enrollments()
    timetable_by_class_day, timetable_by_class_day_period = load_timetables()

    homeroom_records = build_homeroom_records(excusal_rows)

    attendance_records = build_attendance_records(
        excusal_rows,
        student_to_classes,
        timetable_by_class_day,
        timetable_by_class_day_period,
    )

    if not homeroom_records and not attendance_records:
        log("No attendance records built. Nothing to write to ManageBac.")
        return

    access_token = get_access_token()

    successful_records: List[Dict[str, Any]] = []

    for record in homeroom_records:
        put_homeroom_attendance(access_token, record)
        successful_records.append(record)
        time.sleep(0.35)

    records_by_class: Dict[int, List[Dict[str, Any]]] = defaultdict(list)

    for record in attendance_records:
        records_by_class[int(record["class_id"])].append(record)

    for class_id, class_records in records_by_class.items():
        put_attendance_batch(access_token, class_id, class_records)
        successful_records.extend(class_records)
        time.sleep(0.35)

    append_attendance_log(successful_records)
    post_callback(successful_records)

    log("Attendance excusal writeback completed successfully")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        log(f"ERROR: {exc}")
        sys.exit(1)

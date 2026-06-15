import os
import time
import json
import random
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock
from typing import Any, Dict, List, Optional

import requests
import pandas as pd

# --- Config / auth -----------------------------------------------------------

MB_BASE_URL = os.getenv("MB_BASE_URL")
MB_CLIENT_ID = os.getenv("MB_CLIENT_ID")
MB_CLIENT_SECRET = os.getenv("MB_CLIENT_SECRET")
MB_SCHOOL_URL = os.getenv("MB_SCHOOL_URL")
MB_TOKEN_URL = os.getenv("MB_TOKEN_URL")

missing = [
    name for name, value in {
        "MB_BASE_URL": MB_BASE_URL,
        "MB_CLIENT_ID": MB_CLIENT_ID,
        "MB_CLIENT_SECRET": MB_CLIENT_SECRET,
        "MB_SCHOOL_URL": MB_SCHOOL_URL,
        "MB_TOKEN_URL": MB_TOKEN_URL,
    }.items()
    if not value
]

if missing:
    raise RuntimeError(f"Missing required environment variables: {', '.join(missing)}")

BASE_URL = MB_BASE_URL.rstrip("/")

MIN_SECONDS_BETWEEN_REQUESTS = float(os.getenv("MIN_SECONDS_BETWEEN_REQUESTS", "0.35"))
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "6"))
PER_PAGE = int(os.getenv("PER_PAGE", "100"))
WORKERS = int(os.getenv("WORKERS", "1"))

_last_request_ts: float = 0.0
_access_token: Optional[str] = None
_token_expires_at: float = 0.0

_request_lock = Lock()
_token_lock = Lock()


def get_access_token() -> str:
    global _access_token, _token_expires_at

    with _token_lock:
        now = time.time()

        if _access_token and now < (_token_expires_at - 60):
            return _access_token

        print("Requesting new ManageBac OAuth access token...")

        payload = {
            "grant_type": "client_credentials",
            "client_id": MB_CLIENT_ID,
            "client_secret": MB_CLIENT_SECRET,
            "school_url": MB_SCHOOL_URL,
        }

        resp = requests.post(
            MB_TOKEN_URL,
            data=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=60,
        )

        resp.raise_for_status()
        data = resp.json()

        token = data.get("access_token")
        if not token:
            raise RuntimeError(f"Token response did not include access_token. Response: {data}")

        expires_in = int(data.get("expires_in", 3600))

        _access_token = token
        _token_expires_at = now + expires_in

        print(f"✅ Access token received. Expires in {expires_in} seconds.")
        return _access_token


def build_headers() -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {get_access_token()}",
        "Content-Type": "application/json",
    }


def _throttle() -> None:
    global _last_request_ts

    with _request_lock:
        now = time.time()
        elapsed = now - _last_request_ts

        if elapsed < MIN_SECONDS_BETWEEN_REQUESTS:
            time.sleep(MIN_SECONDS_BETWEEN_REQUESTS - elapsed)

        _last_request_ts = time.time()


def _request_with_retry(
    method: str,
    url: str,
    params: Optional[Dict[str, Any]] = None,
) -> Any:
    global _access_token, _token_expires_at

    attempt = 0

    while True:
        attempt += 1
        _throttle()

        resp = requests.request(
            method,
            url,
            headers=build_headers(),
            params=params,
            timeout=60,
        )

        if resp.status_code == 401 and attempt < MAX_RETRIES:
            print("⚠️  HTTP 401 received. Refreshing token and retrying...")
            with _token_lock:
                _access_token = None
                _token_expires_at = 0.0
            time.sleep(1)
            continue

        if resp.status_code in RETRYABLE_STATUS:
            if attempt >= MAX_RETRIES:
                raise RuntimeError(
                    f"Max retries exceeded for {url} "
                    f"(status {resp.status_code}): {resp.text[:500]}"
                )

            backoff = min(30.0, (2 ** (attempt - 1)) + random.uniform(0, 0.5))
            print(
                f"⚠️  Retryable HTTP {resp.status_code} on {url} "
                f"(attempt {attempt}/{MAX_RETRIES}). Sleeping {backoff:.1f}s"
            )
            time.sleep(backoff)
            continue

        if not resp.ok:
            raise RuntimeError(
                f"Request failed for {url} "
                f"(status {resp.status_code}): {resp.text[:1000]}"
            )

        return resp.json()


def _unwrap_payload(payload: Any) -> Any:
    if isinstance(payload, dict) and "body" in payload and isinstance(payload["body"], dict):
        return payload["body"]

    return payload


def fetch_paginated(
    root_url: str,
    root_key: str,
    extra_params: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []

    params = dict(extra_params or {})
    params["per_page"] = PER_PAGE
    params["page"] = 1

    data = _unwrap_payload(_request_with_retry("GET", root_url, params=params))

    page_items = data.get(root_key, []) if isinstance(data, dict) else []

    if isinstance(page_items, list):
        items.extend(page_items)

    meta = data.get("meta", {}) if isinstance(data, dict) else {}
    total_pages = int(meta.get("total_pages", 1) or 1)

    print(
        f"Fetched {len(page_items) if isinstance(page_items, list) else 0} {root_key} "
        f"on page 1 (total_pages={total_pages})"
    )

    for page in range(2, total_pages + 1):
        params["page"] = page

        data = _unwrap_payload(_request_with_retry("GET", root_url, params=params))

        page_items = data.get(root_key, []) if isinstance(data, dict) else []

        if isinstance(page_items, list):
            items.extend(page_items)

        print(
            f"Fetched {len(page_items) if isinstance(page_items, list) else 0} {root_key} "
            f"on page {page} (total_pages={total_pages})"
        )

    print(f"Total {root_key} fetched: {len(items)}")
    return items


def clean_class_name_in_place(raw: str) -> str:
    if not isinstance(raw, str):
        return ""

    s = raw.strip()

    prefixes = ["CAIE IGCSE ", "CAIE LS ", "IB DP ", "HS "]

    for p in prefixes:
        if s.startswith(p):
            s = s[len(p):].strip()
            break

    cut = s.find(" (Year")
    if cut != -1:
        s = s[:cut].strip()

    cut = s.find(" (Grade")
    if cut != -1:
        s = s[:cut].strip()

    return s


def normalise_grade_number(value: Any) -> Optional[int]:
    if value is None:
        return None

    value_as_text = str(value).strip()

    if not value_as_text.isdigit():
        return None

    return int(value_as_text)


def keep_year_7_to_13_class(cls: Dict[str, Any]) -> bool:
    grade_number = normalise_grade_number(cls.get("grade_number"))
    return grade_number is not None and 7 <= grade_number <= 13


def normalize_class_obj(obj: Dict[str, Any]) -> Dict[str, Any]:
    if isinstance(obj, dict) and "class" in obj and isinstance(obj["class"], dict):
        return obj["class"]

    return obj


def fetch_class_roster(class_id: int) -> Dict[str, Any]:
    url = f"{BASE_URL}/classes/{class_id}/students"
    data = _unwrap_payload(_request_with_retry("GET", url))
    return data if isinstance(data, dict) else {}


def fetch_one_class_enrollment(row: Dict[str, Any]) -> List[Dict[str, Any]]:
    class_id = int(row["class_id_mb"])

    roster = fetch_class_roster(class_id)

    student_ids = roster.get("student_ids", [])
    student_levels = roster.get("student_levels", {})

    rows: List[Dict[str, Any]] = []

    if not isinstance(student_ids, list):
        return rows

    for sid in student_ids:
        if not isinstance(sid, int):
            continue

        level = (
            student_levels.get(str(sid))
            if isinstance(student_levels, dict)
            else None
        )

        rows.append(
            {
                "class_id_mb": class_id,
                "student_id_mb": sid,
                "student_level": level,
            }
        )

    return rows


def main() -> None:
    print("Fetching classes...")

    raw_classes = fetch_paginated(
        f"{BASE_URL}/classes",
        root_key="classes",
    )

    before_year_filter = len(raw_classes)

    filtered_classes = [
        normalize_class_obj(c)
        for c in raw_classes
        if keep_year_7_to_13_class(normalize_class_obj(c))
    ]

    after_year_filter = len(filtered_classes)

    print(f"Year level filter using grade_number (7–13): {before_year_filter} → {after_year_filter}")

    class_rows: List[Dict[str, Any]] = []

    for c2 in filtered_classes:
        class_id = c2.get("id")

        if not isinstance(class_id, int):
            continue

        teachers = c2.get("teachers", []) if isinstance(c2.get("teachers"), list) else []

        report_teacher_ids: List[int] = []

        for t in teachers:
            if not isinstance(t, dict):
                continue

            if t.get("show_on_reports") is True and t.get("teacher_archived") is not True:
                tid = t.get("teacher_id")

                if isinstance(tid, int):
                    report_teacher_ids.append(tid)

        class_rows.append(
            {
                "class_id_mb": class_id,
                "class_name_clean": clean_class_name_in_place(c2.get("name", "")),
                "grade": c2.get("grade", ""),
                "program": c2.get("program", ""),
                "report_teacher_ids_json": json.dumps(
                    report_teacher_ids,
                    ensure_ascii=False,
                ),
            }
        )

    classes_df = pd.DataFrame(class_rows)

    if classes_df.empty:
        raise RuntimeError("No Year 7–13 classes returned after filtering.")

    enrollment_rows: List[Dict[str, Any]] = []

    total_classes = len(classes_df)
    class_records = classes_df.to_dict("records")

    if WORKERS <= 1:
        print("Fetching rosters with 1 worker...")

        for idx, c in enumerate(class_records, start=1):
            class_id = int(c["class_id_mb"])
            print(f"[{idx}/{total_classes}] Fetching roster: class_id={class_id}")
            enrollment_rows.extend(fetch_one_class_enrollment(c))

    else:
        print(f"Fetching rosters with {WORKERS} workers...")

        with ThreadPoolExecutor(max_workers=WORKERS) as executor:
            future_to_class_id = {
                executor.submit(fetch_one_class_enrollment, c): int(c["class_id_mb"])
                for c in class_records
            }

            completed = 0

            for future in as_completed(future_to_class_id):
                completed += 1
                class_id = future_to_class_id[future]

                try:
                    rows = future.result()
                except Exception as exc:
                    raise RuntimeError(
                        f"Failed while fetching roster for class_id={class_id}"
                    ) from exc

                enrollment_rows.extend(rows)

                print(
                    f"[{completed}/{total_classes}] Completed roster: "
                    f"class_id={class_id}, rows={len(rows)}"
                )

    enroll_df = pd.DataFrame(enrollment_rows)

    out = enroll_df.merge(
        classes_df,
        on="class_id_mb",
        how="left",
        validate="many_to_one",
    )

    preferred_order = [
        "class_id_mb",
        "class_name_clean",
        "grade",
        "program",
        "report_teacher_ids_json",
        "student_id_mb",
        "student_level",
    ]

    ordered_cols = [c for c in preferred_order if c in out.columns] + [
        c for c in out.columns if c not in preferred_order
    ]

    out = out[ordered_cols]

    out.to_parquet("output.parquet", index=False)
    out.to_csv("output.csv", index=False, encoding="utf-8-sig")

    print(f"✅ Wrote output.parquet with {len(out):,} rows.")
    print(f"✅ Wrote output.csv with {len(out):,} rows.")


if __name__ == "__main__":
    main()

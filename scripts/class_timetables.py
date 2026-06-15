import os
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock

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
    raise ValueError(f"Missing required environment variables: {', '.join(missing)}")

BASE_URL = MB_BASE_URL.rstrip("/")
CLASSES_URL = f"{BASE_URL}/classes"

TARGET_TIMETABLE_ACADEMIC_YEAR_NAME = (
    os.getenv("MB_TIMETABLE_ACADEMIC_YEAR_NAME")
    or os.getenv("MB_ACADEMIC_YEAR_NAME")
)

MIN_SECONDS_BETWEEN_REQUESTS = float(
    os.getenv("MIN_SECONDS_BETWEEN_REQUESTS", "0.35")
)

MAX_RETRIES = int(os.getenv("MAX_RETRIES", "6"))
PER_PAGE = int(os.getenv("PER_PAGE", "100"))
WORKERS = int(os.getenv("WORKERS", "1"))

RETRYABLE_STATUS = {429, 500, 502, 503, 504}

_access_token = None
_token_expires_at = 0.0
_last_request_ts = 0.0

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

        try:
            resp.raise_for_status()
        except requests.HTTPError as e:
            print("❌ Token request failed:")
            print("Status:", resp.status_code)
            print("Body:", resp.text[:2000])
            raise e

        data = resp.json()

        token = data.get("access_token")
        if not token:
            raise ValueError(
                f"Token response did not include access_token. Response: {data}"
            )

        expires_in = int(data.get("expires_in", 3600))

        _access_token = token
        _token_expires_at = now + expires_in

        print(f"✅ Access token received. Expires in {expires_in} seconds.")
        return _access_token


def build_headers() -> dict:
    return {
        "Authorization": f"Bearer {get_access_token()}",
        "Content-Type": "application/json",
    }


# --- HTTP helpers ------------------------------------------------------------

def throttle() -> None:
    global _last_request_ts

    with _request_lock:
        now = time.time()
        elapsed = now - _last_request_ts

        if elapsed < MIN_SECONDS_BETWEEN_REQUESTS:
            time.sleep(MIN_SECONDS_BETWEEN_REQUESTS - elapsed)

        _last_request_ts = time.time()


def request_get(
    url: str,
    params: dict | None = None,
    timeout: int = 60,
):
    global _access_token, _token_expires_at

    params = params or {}

    for attempt in range(1, MAX_RETRIES + 1):
        throttle()

        resp = requests.get(
            url,
            headers=build_headers(),
            params=params,
            timeout=timeout,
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
                    f"(status {resp.status_code}): {resp.text[:1000]}"
                )

            wait = min(30, 1.5 * (2 ** (attempt - 1)))

            print(
                f"⚠️  Retryable HTTP {resp.status_code} on {url} "
                f"(attempt {attempt}/{MAX_RETRIES}). Sleeping {wait:.1f}s"
            )

            time.sleep(wait)
            continue

        try:
            resp.raise_for_status()
        except requests.HTTPError as e:
            print("❌ Request failed:")
            print("URL:", url)
            print("Params:", params)
            print("Status:", resp.status_code)
            print("Body (first 2000 chars):", resp.text[:2000])
            raise e

        return resp.json()

    raise RuntimeError(f"Exceeded retries for {url} with params={params}")


def fetch_paginated(
    url: str,
    root_key: str,
    per_page: int = 100,
    extra_params: dict | None = None,
):
    all_items = []
    page = 1
    extra_params = extra_params or {}

    while True:
        params = {"page": page, "per_page": per_page, **extra_params}
        data = request_get(url, params=params)

        items = data.get(root_key, []) or []
        meta = data.get("meta", {}) or {}

        if not items:
            break

        all_items.extend(items)

        current_page = meta.get("current_page", page)
        total_pages = meta.get("total_pages")
        api_per_page = meta.get("per_page")

        print(
            f"Fetched {len(items)} {root_key} on page {current_page} "
            f"(requested_per_page={per_page}, api_per_page={api_per_page}, total_pages={total_pages})"
        )

        if total_pages is not None and current_page >= total_pages:
            break

        page += 1

    print(f"Total {root_key} fetched: {len(all_items)}")
    return all_items


# --- Transform helpers --------------------------------------------------------

def clean_class_name_in_place(raw: str) -> str:
    if not isinstance(raw, str):
        return raw

    prefixes = ["CAIE IGCSE ", "CAIE LS ", "IB DP ", "HS "]

    for prefix in prefixes:
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
            break

    marker = " (Year"
    idx = raw.find(marker)

    if idx != -1:
        raw = raw[:idx]

    return raw.strip()


def normalise_grade_number(value):
    if value is None:
        return None

    value_as_text = str(value).strip()

    if not value_as_text.isdigit():
        return None

    return int(value_as_text)


def keep_year_7_to_13_class(cls: dict) -> bool:
    grade_number = normalise_grade_number(cls.get("grade_number"))
    return grade_number is not None and 7 <= grade_number <= 13


def unwrap_timetable_response(payload: dict):
    if not isinstance(payload, dict):
        return None

    if isinstance(payload.get("timetable"), dict):
        return payload.get("timetable")

    body = payload.get("body")

    if isinstance(body, dict) and isinstance(body.get("timetable"), dict):
        return body.get("timetable")

    return None


def fetch_one_timetable(class_id: int) -> list[dict]:
    url = f"{BASE_URL}/classes/{class_id}/timetable"

    payload = request_get(url)
    timetable = unwrap_timetable_response(payload)

    rows = []

    if not timetable:
        rows.append({
            "class_id": class_id,
            "academic_year_id": None,
            "academic_year_name": None,
            "academic_year_start_date": None,
            "academic_year_end_date": None,
            "period_starts_count_from": None,
            "slot_day": None,
            "slot_period": None,
            "slot_location": None,
            "slot_enabled": None,
        })
        return rows

    academic_years = timetable.get("academic_years") or []

    if not isinstance(academic_years, list) or not academic_years:
        rows.append({
            "class_id": class_id,
            "academic_year_id": None,
            "academic_year_name": None,
            "academic_year_start_date": None,
            "academic_year_end_date": None,
            "period_starts_count_from": None,
            "slot_day": None,
            "slot_period": None,
            "slot_location": None,
            "slot_enabled": None,
        })
        return rows

    for ay in academic_years:
        ay_name = ay.get("name")

        if (
            TARGET_TIMETABLE_ACADEMIC_YEAR_NAME
            and ay_name != TARGET_TIMETABLE_ACADEMIC_YEAR_NAME
        ):
            continue

        slots = ay.get("slots") or []

        if not isinstance(slots, list) or not slots:
            rows.append({
                "class_id": class_id,
                "academic_year_id": ay.get("id"),
                "academic_year_name": ay_name,
                "academic_year_start_date": ay.get("start_date"),
                "academic_year_end_date": ay.get("end_date"),
                "period_starts_count_from": ay.get("period_starts_count_from"),
                "slot_day": None,
                "slot_period": None,
                "slot_location": None,
                "slot_enabled": None,
            })
            continue

        for slot in slots:
            rows.append({
                "class_id": class_id,
                "academic_year_id": ay.get("id"),
                "academic_year_name": ay_name,
                "academic_year_start_date": ay.get("start_date"),
                "academic_year_end_date": ay.get("end_date"),
                "period_starts_count_from": ay.get("period_starts_count_from"),
                "slot_day": slot.get("day"),
                "slot_period": slot.get("period"),
                "slot_location": slot.get("location"),
                "slot_enabled": slot.get("enabled"),
            })

    return rows


# --- Main --------------------------------------------------------------------

def main():
    print("Fetching classes (to get class_ids)...")

    classes = fetch_paginated(
        CLASSES_URL,
        root_key="classes",
        per_page=PER_PAGE,
    )

    before_year_filter = len(classes)

    classes = [c for c in classes if keep_year_7_to_13_class(c)]

    after_year_filter = len(classes)

    print(
        f"Year level filter using grade_number (7–13): "
        f"{before_year_filter} → {after_year_filter}"
    )

    class_dim = []
    class_ids = []

    for c in classes:
        class_id = c.get("id")

        if not class_id:
            continue

        class_ids.append(class_id)

        class_dim.append({
            "class_id": class_id,
            "uniq_id": c.get("uniq_id"),
            "class_name": clean_class_name_in_place(c.get("name", "")),
            "program": c.get("program"),
            "program_code": c.get("program_code"),
            "grade": c.get("grade"),
            "grade_number": normalise_grade_number(c.get("grade_number")),
        })

    print(f"Classes with IDs after filtering: {len(class_ids)}")

    dim_df = pd.DataFrame(class_dim)

    rows = []
    total = len(class_ids)

    if WORKERS <= 1:
        print("Fetching timetables with 1 worker...")

        for idx, class_id in enumerate(class_ids, start=1):
            print(f"[{idx}/{total}] Fetching timetable: class_id={class_id}")
            rows.extend(fetch_one_timetable(class_id))

    else:
        print(f"Fetching timetables with {WORKERS} workers...")

        with ThreadPoolExecutor(max_workers=WORKERS) as executor:
            future_to_class_id = {
                executor.submit(fetch_one_timetable, class_id): class_id
                for class_id in class_ids
            }

            completed = 0

            for future in as_completed(future_to_class_id):
                completed += 1

                class_id = future_to_class_id[future]

                try:
                    timetable_rows = future.result()
                except Exception as exc:
                    raise RuntimeError(
                        f"Failed while fetching timetable for class_id={class_id}"
                    ) from exc

                rows.extend(timetable_rows)

                print(
                    f"[{completed}/{total}] Completed timetable: "
                    f"class_id={class_id}, rows={len(timetable_rows)}"
                )

    print(f"Total rows produced: {len(rows)}")

    df = pd.DataFrame(rows)

    if not dim_df.empty:
        df = df.merge(dim_df, on="class_id", how="left")

    preferred_order = [
        "class_id",
        "uniq_id",
        "class_name",
        "program",
        "program_code",
        "grade",
        "grade_number",
        "academic_year_id",
        "academic_year_name",
        "academic_year_start_date",
        "academic_year_end_date",
        "period_starts_count_from",
        "slot_day",
        "slot_period",
        "slot_location",
        "slot_enabled",
    ]

    df = df[
        [c for c in preferred_order if c in df.columns]
        + [c for c in df.columns if c not in preferred_order]
    ]

    parquet_output_path = "output.parquet"
    csv_output_path = "output.csv"

    df.to_parquet(parquet_output_path, index=False)
    df.to_csv(csv_output_path, index=False, encoding="utf-8-sig")

    print(f"✅ Parquet file created: {os.path.abspath(parquet_output_path)}")
    print(f"✅ CSV file created: {os.path.abspath(csv_output_path)}")
    print("Total rows in output:", len(df))


if __name__ == "__main__":
    main()

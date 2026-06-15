import os
import json
import time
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

INCLUDE_ARCHIVED_CLASSES = (
    os.getenv("MB_INCLUDE_ARCHIVED_CLASSES", "false").strip().lower()
    in {"true", "1", "yes"}
)

_access_token = None
_token_expires_at = 0.0


def get_access_token() -> str:
    global _access_token, _token_expires_at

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
        raise ValueError(f"Token response did not include access_token. Response: {data}")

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


# --- API rate limiting -------------------------------------------------------

MIN_SECONDS_BETWEEN_REQUESTS = 0.35
_last_request_ts = 0.0

RETRYABLE_STATUS = {429, 500, 502, 503, 504}


# --- HTTP helpers ------------------------------------------------------------

def request_get(url: str, params: dict | None = None, max_retries: int = 6, timeout: int = 60):
    global _last_request_ts, _access_token, _token_expires_at
    params = params or {}

    for attempt in range(max_retries + 1):
        now = time.time()
        elapsed = now - _last_request_ts
        if elapsed < MIN_SECONDS_BETWEEN_REQUESTS:
            time.sleep(MIN_SECONDS_BETWEEN_REQUESTS - elapsed)
        _last_request_ts = time.time()

        resp = requests.get(url, headers=build_headers(), params=params, timeout=timeout)

        if resp.status_code == 401 and attempt < max_retries:
            print("⚠️  HTTP 401 received. Refreshing token and retrying...")
            _access_token = None
            _token_expires_at = 0.0
            time.sleep(1)
            continue

        if resp.status_code in RETRYABLE_STATUS:
            wait = min(30, 1.5 * (2 ** attempt))
            print(
                f"⚠️  Retryable HTTP {resp.status_code} on {url} "
                f"(attempt {attempt + 1}/{max_retries + 1}). Sleeping {wait:.1f}s"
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


def fetch_paginated(url: str, root_key: str, per_page: int = 100, extra_params: dict | None = None):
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

        print(
            f"Fetched {len(items)} {root_key} on page {current_page} "
            f"(total_pages={total_pages})"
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

    idx = raw.find(" (Year")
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


def report_teachers(cls: dict):
    teachers = cls.get("teachers") or []
    if not isinstance(teachers, list):
        teachers = []

    report_teacher_ids: list[int] = []
    report_teachers_list: list[dict] = []

    for t in teachers:
        if not isinstance(t, dict):
            continue

        if t.get("show_on_reports") is True and t.get("teacher_archived") is not True:
            tid = t.get("teacher_id")
            if isinstance(tid, int):
                report_teacher_ids.append(tid)
                report_teachers_list.append(
                    {
                        "teacher_id": tid,
                        "show_on_reports": True,
                        "teacher_archived": bool(t.get("teacher_archived", False)),
                    }
                )

    first_id = report_teacher_ids[0] if report_teacher_ids else None
    return report_teachers_list, report_teacher_ids, first_id


# --- Main --------------------------------------------------------------------

def main():
    print("Fetching classes...")
    classes = fetch_paginated(CLASSES_URL, root_key="classes", per_page=200)

    if not INCLUDE_ARCHIVED_CLASSES:
        before = len(classes)
        classes = [c for c in classes if not c.get("archived", False)]
        after = len(classes)
        print(f"Archived filter: {before} → {after}")

    before_year_filter = len(classes)
    classes = [c for c in classes if keep_year_7_to_13_class(c)]
    after_year_filter = len(classes)

    print(f"Year level filter using grade_number (7–13): {before_year_filter} → {after_year_filter}")

    rows = []

    for c in classes:
        grade_number = normalise_grade_number(c.get("grade_number"))

        report_teachers_list, report_teacher_ids, first_report_teacher_id = report_teachers(c)

        rows.append(
            {
                "class_id": c.get("id"),
                "class_name": clean_class_name_in_place(c.get("name", "")),
                "uniq_id": c.get("uniq_id"),
                "class_section": c.get("class_section"),

                "program": c.get("program"),
                "program_code": c.get("program_code"),

                "grade": c.get("grade"),
                "grade_number": grade_number,

                "applicable_levels_json": json.dumps(
                    c.get("applicable_levels") or [],
                    ensure_ascii=False
                ),

                "subject_id": c.get("subject_id"),
                "subject_name": c.get("subject_name"),
                "subject_group": c.get("subject_group"),
                "subject_group_id": c.get("subject_group_id"),

                "subject_option_json": json.dumps(
                    c.get("subject_option") or [],
                    ensure_ascii=False
                ),

                "start_term_id": c.get("start_term_id"),
                "end_term_id": c.get("end_term_id"),

                "created_at": c.get("created_at"),
                "updated_at": c.get("updated_at"),

                "report_teacher_id": first_report_teacher_id,

                "report_teacher_ids_json": json.dumps(
                    report_teacher_ids,
                    ensure_ascii=False
                ),

                "report_teachers_json": json.dumps(
                    report_teachers_list,
                    ensure_ascii=False
                ),

                "teachers_json": json.dumps(
                    c.get("teachers") or [],
                    ensure_ascii=False
                ),

                "archived": bool(c.get("archived", False))
                if "archived" in c
                else None,
            }
        )

    print(f"Total rows produced: {len(rows)}")

    df = pd.DataFrame(rows)

    preferred_order = [
        "class_id",
        "class_name",
        "uniq_id",
        "class_section",

        "program",
        "program_code",

        "grade",
        "grade_number",

        "applicable_levels_json",

        "subject_id",
        "subject_name",
        "subject_group",
        "subject_group_id",
        "subject_option_json",

        "start_term_id",
        "end_term_id",

        "created_at",
        "updated_at",

        "report_teacher_id",
        "report_teacher_ids_json",
        "report_teachers_json",
        "teachers_json",

        "archived",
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

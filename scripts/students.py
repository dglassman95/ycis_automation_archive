import os
import json
import time
import requests
import pandas as pd
from typing import Optional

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
STUDENTS_URL = f"{BASE_URL}/students"

INCLUDE_ARCHIVED_STUDENTS = (
    os.getenv("MB_INCLUDE_ARCHIVED_STUDENTS", "false").strip().lower()
    in {"true", "1", "yes"}
)

MIN_SECONDS_BETWEEN_REQUESTS = float(os.getenv("MIN_SECONDS_BETWEEN_REQUESTS", "0.35"))
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "6"))
PER_PAGE = int(os.getenv("PER_PAGE", "500"))

RETRYABLE_STATUS = {429, 500, 502, 503, 504}

_last_request_ts = 0.0
_access_token: Optional[str] = None
_token_expires_at: float = 0.0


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


# --- HTTP helpers ------------------------------------------------------------

def request_get(url: str, params: dict | None = None, timeout: int = 60):
    """GET with global rate limit + exponential backoff for retryable errors."""
    params = params or {}

    global _last_request_ts, _access_token, _token_expires_at

    for attempt in range(1, MAX_RETRIES + 1):
        now = time.time()
        elapsed = now - _last_request_ts

        if elapsed < MIN_SECONDS_BETWEEN_REQUESTS:
            time.sleep(MIN_SECONDS_BETWEEN_REQUESTS - elapsed)

        _last_request_ts = time.time()

        resp = requests.get(
            url,
            headers=build_headers(),
            params=params,
            timeout=timeout,
        )

        if resp.status_code == 401 and attempt < MAX_RETRIES:
            print("⚠️  HTTP 401 received. Refreshing token and retrying...")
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
    per_page: int = 500,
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

def student_full_name(s: dict) -> str:
    if s.get("name"):
        return s.get("name")

    return f"{s.get('first_name', '')} {s.get('last_name', '')}".strip()


def merge_homeroom_advisor_ids(s: dict) -> list[int]:
    ids: list[int] = []

    primary = s.get("homeroom_advisor_id")

    if isinstance(primary, int):
        ids.append(primary)

    additional = s.get("additional_homeroom_advisor_ids") or []

    if isinstance(additional, list):
        ids.extend(x for x in additional if isinstance(x, int))

    seen = set()
    merged: list[int] = []

    for x in ids:
        if x not in seen:
            merged.append(x)
            seen.add(x)

    return merged


# --- Main --------------------------------------------------------------------

def main():
    print("Fetching students...")

    students = fetch_paginated(
        STUDENTS_URL,
        root_key="students",
        per_page=PER_PAGE,
    )

    if not INCLUDE_ARCHIVED_STUDENTS:
        before = len(students)
        students = [s for s in students if not s.get("archived", False)]
        print(f"Filtered archived students: {before} → {len(students)} (archived excluded)")

    rows = []
    missing_internal = 0
    missing_class_grade = 0
    missing_class_grade_number = 0

    for s in students:
        internal_id = s.get("student_id") or s.get("identifier")

        if not internal_id:
            missing_internal += 1

        class_grade = s.get("class_grade")
        class_grade_number = s.get("class_grade_number")

        if class_grade is None:
            missing_class_grade += 1

        if class_grade_number is None:
            missing_class_grade_number += 1

        homeroom_ids = merge_homeroom_advisor_ids(s)

        rows.append({
            "student_id_mb": s.get("id"),
            "student_id_internal": internal_id,

            "student_name": student_full_name(s),
            "first_name": s.get("first_name"),
            "last_name": s.get("last_name"),
            "nickname": s.get("nickname"),

            "class_grade": class_grade,
            "class_grade_number": class_grade_number,

            "homeroom_advisor_ids": json.dumps(homeroom_ids, ensure_ascii=False),

            "email": s.get("email"),
            "gender": s.get("gender"),

            "archived": bool(s.get("archived", False)),
            "status": s.get("status"),

            "nationalities_json": json.dumps(s.get("nationalities") or [], ensure_ascii=False),
            "languages_json": json.dumps(s.get("languages") or [], ensure_ascii=False),

            "student_raw_json": json.dumps(s, ensure_ascii=False),
        })

    print(f"Total rows produced: {len(rows)}")
    print(f"Missing student_id_internal (student_id/identifier): {missing_internal}")
    print(f"Missing class_grade: {missing_class_grade}")
    print(f"Missing class_grade_number: {missing_class_grade_number}")

    df = pd.DataFrame(rows)

    preferred_order = [
        "student_id_mb",
        "student_id_internal",
        "student_name",
        "first_name",
        "last_name",
        "nickname",
        "class_grade",
        "class_grade_number",
        "homeroom_advisor_ids",
        "email",
        "gender",
        "archived",
        "status",
        "nationalities_json",
        "languages_json",
        "student_raw_json",
    ]

    df = df[
        [c for c in preferred_order if c in df.columns]
        + [c for c in df.columns if c not in preferred_order]
    ]

    output_path = "output.parquet"

    df.to_parquet(output_path, index=False)

    print(f"✅ Parquet file created: {os.path.abspath(output_path)}")
    print("Total rows in output:", len(df))


if __name__ == "__main__":
    main()

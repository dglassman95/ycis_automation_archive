import os
import re
import json
import time
import threading
import requests
import pandas as pd

from typing import Optional
from concurrent.futures import ThreadPoolExecutor, as_completed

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

TARGET_ACADEMIC_YEAR_NAME = os.getenv("MB_ACADEMIC_YEAR_NAME")
if not TARGET_ACADEMIC_YEAR_NAME:
    raise ValueError(
        "Missing MB_ACADEMIC_YEAR_NAME — make sure it's defined in GitHub Secrets/Variables."
    )

BASE_URL = MB_BASE_URL.rstrip("/")

ACADEMIC_YEARS_URL = f"{BASE_URL}/school/academic-years"
CLASSES_URL = f"{BASE_URL}/classes"
TEACHERS_URL = f"{BASE_URL}/teachers"
STUDENTS_URL = f"{BASE_URL}/students"

MB_TERM_NAMES = os.getenv("MB_TERM_NAMES", "").strip()

TARGET_TERM_NAMES = (
    [t.strip() for t in MB_TERM_NAMES.split(",") if t.strip()]
    if MB_TERM_NAMES
    else None
)

TARGET_CLASS_PROGRAMS = {
    "IB Diploma",
    "Cambridge IGCSE",
    "Cambridge Lower Secondary",
    "High School",
}

PROGRAM_KEY_BY_CLASS_PROGRAM = {
    "IB Diploma": "diploma",
    "Cambridge Lower Secondary": "cam_s1",
    "Cambridge IGCSE": "cam_s2",
    "High School": "hs",
}

MIN_SECONDS_BETWEEN_REQUESTS = float(
    os.getenv("MIN_SECONDS_BETWEEN_REQUESTS", "0.35")
)
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "6"))
PER_PAGE = int(os.getenv("PER_PAGE", "100"))
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "5"))

RETRYABLE_STATUS = {429, 500, 502, 503, 504}

_last_request_ts = 0.0
_access_token: Optional[str] = None
_token_expires_at: float = 0.0

_request_lock = threading.Lock()
_token_lock = threading.Lock()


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

def request_get(
    url: str,
    params: dict | None = None,
    timeout: int = 60,
):
    """GET with shared rate limit + exponential backoff for retryable errors."""

    params = params or {}

    global _last_request_ts, _access_token, _token_expires_at

    for attempt in range(1, MAX_RETRIES + 1):
        with _request_lock:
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

            with _token_lock:
                _access_token = None
                _token_expires_at = 0.0

            time.sleep(1)
            continue

        if resp.status_code in RETRYABLE_STATUS and attempt < MAX_RETRIES:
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
            print("Body first 2000 chars:", resp.text[:2000])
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

        current_page = meta.get("current_page", page)
        total_pages = meta.get("total_pages")
        api_per_page = meta.get("per_page")

        print(
            f"Fetched {len(items)} {root_key} on page {current_page} "
            f"(requested_per_page={per_page}, api_per_page={api_per_page}, total_pages={total_pages})"
        )

        if not items:
            print("Response keys:", list(data.keys()))
            break

        all_items.extend(items)

        if total_pages is not None and current_page >= total_pages:
            break

        page += 1

    print(f"Total {root_key} fetched: {len(all_items)}")
    return all_items


# --- Transform helpers --------------------------------------------------------

def parse_year_level(value: str):
    if not isinstance(value, str):
        return None

    match = re.search(r"(\d+)", value)
    return int(match.group(1)) if match else None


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


def teacher_full_name(t: dict) -> str:
    return f"{t.get('first_name', '')} {t.get('last_name', '')}".strip()


# --- Academic year + term resolution -----------------------------------------

def resolve_academic_year_terms():
    print("Fetching academic years...")

    data = request_get(ACADEMIC_YEARS_URL)

    academic_years_obj = data.get("academic_years", {}) or {}
    available_program_keys = list(academic_years_obj.keys())

    print("Academic year program keys available:", available_program_keys)

    terms_by_program_key = {}

    for program_key, payload in academic_years_obj.items():
        years = (payload or {}).get("academic_years", []) or []

        target_year = None

        for y in years:
            if y.get("name") == TARGET_ACADEMIC_YEAR_NAME:
                target_year = y
                break

        if not target_year:
            continue

        terms = target_year.get("academic_terms", []) or []

        if TARGET_TERM_NAMES is not None:
            wanted = set(TARGET_TERM_NAMES)
            terms = [t for t in terms if (t.get("name") or "") in wanted]

        terms = [t for t in terms if t.get("id") and t.get("name")]

        terms_by_program_key[program_key] = terms

    return terms_by_program_key, available_program_keys


# --- Students mapping ---------------------------------------------------------

def fetch_students_internal_id_map():
    print("Fetching students for MB id to internal student_id mapping...")

    students = fetch_paginated(
        STUDENTS_URL,
        root_key="students",
        per_page=500,
    )

    mb_to_internal = {}
    missing_internal = 0

    for s in students:
        mb_id = s.get("id")

        if mb_id is None:
            continue

        internal_id = s.get("student_id") or s.get("identifier")

        if not internal_id:
            missing_internal += 1

        mb_to_internal[mb_id] = internal_id

    print(
        f"Students in mapping: {len(mb_to_internal)} "
        f"(missing_internal_id={missing_internal})"
    )

    return mb_to_internal


# --- Term grades fetch --------------------------------------------------------

def fetch_term_grades_for_class(class_id: int, term_id: int):
    url = f"{BASE_URL}/classes/{class_id}/assessments/term/{term_id}/term-grades"

    return fetch_paginated(
        url,
        root_key="students",
        per_page=PER_PAGE,
        extra_params={
            "unenrolled_only": "true",
        },
    )


def process_class_term(
    cls: dict,
    term: dict,
    teachers_by_id: dict,
    mb_student_id_to_internal: dict,
):
    rows = []

    class_id = cls.get("id")
    class_program = cls.get("program")

    teacher_id = None
    teacher_name = ""

    teacher_entries = cls.get("teachers") or []

    show_teachers = [
        t for t in teacher_entries
        if t.get("show_on_reports") is True and t.get("teacher_id")
    ]

    if show_teachers:
        teacher_id = show_teachers[0].get("teacher_id")
        t_obj = teachers_by_id.get(teacher_id)
        teacher_name = teacher_full_name(t_obj) if t_obj else ""

    class_name_clean = clean_class_name_in_place(cls.get("name", ""))
    year_level = parse_year_level(cls.get("grade", ""))

    term_id = term.get("id")
    term_name = term.get("name")

    print(
        f"Fetching unenrolled term grades: "
        f"class_id={class_id}, "
        f"program={class_program}, "
        f"term_id={term_id}, "
        f"term_name={term_name}"
    )

    students = fetch_term_grades_for_class(class_id, term_id)

    for s in students:
        if s.get("archived") is True:
            continue

        term_grade = s.get("term_grade") or {}
        avg = term_grade.get("average") or {}

        rubrics = term_grade.get("rubrics") or []

        rubrics_json = json.dumps(
            rubrics,
            ensure_ascii=False,
        )

        mb_student_id = s.get("id")
        internal_student_id = mb_student_id_to_internal.get(mb_student_id)

        rows.append({
            "academic_year_name": TARGET_ACADEMIC_YEAR_NAME,
            "term_id": term_id,
            "term_name": term_name,
            "unenrolled_only": True,

            "program": class_program,
            "year_level": year_level,

            "class_id": class_id,
            "class_name": class_name_clean,
            "subject_name": cls.get("subject_name", "") or "",
            "subject_group": cls.get("subject_group", "") or "",

            "teacher_id": teacher_id,
            "teacher_name": teacher_name,

            "student_id_mb": mb_student_id,
            "student_id_internal": internal_student_id,
            "student_name": s.get("name", "") or "",

            "term_grade_grade": term_grade.get("grade"),
            "term_grade_percent": avg.get("percent"),
            "term_grade_average_grade": avg.get("grade"),
            "term_grade_rubrics_json": rubrics_json,
        })

    return rows


# --- Main --------------------------------------------------------------------

def main():
    print(f"Using MAX_WORKERS={MAX_WORKERS}")
    print(f"Using MIN_SECONDS_BETWEEN_REQUESTS={MIN_SECONDS_BETWEEN_REQUESTS}")
    print(f"Using PER_PAGE={PER_PAGE}")
    print("Archived students are excluded by ManageBac default behaviour.")
    print("Term grade requests use query parameter: unenrolled_only=true")

    terms_by_program_key, available_program_keys = resolve_academic_year_terms()

    terms_by_class_program = {}
    missing_program_keys = set()

    for class_program, program_key in PROGRAM_KEY_BY_CLASS_PROGRAM.items():
        terms = terms_by_program_key.get(program_key)

        if not terms:
            missing_program_keys.add(program_key)
        else:
            terms_by_class_program[class_program] = terms

    if missing_program_keys:
        raise ValueError(
            "Could not resolve any academic terms for one or more program keys in the target academic year. "
            f"Missing keys, no terms found: {sorted(missing_program_keys)}. "
            f"Available keys from academic-years: {available_program_keys}. "
            "Double-check MB_ACADEMIC_YEAR_NAME matches exactly. "
            "If you set MB_TERM_NAMES, double-check each term name matches exactly."
        )

    print("Resolved terms by class program:")

    for prog, terms in terms_by_class_program.items():
        print(f"  {prog}: {len(terms)} term(s) -> {[t.get('name') for t in terms]}")

    mb_student_id_to_internal = fetch_students_internal_id_map()

    print("Fetching teachers...")

    all_teachers = fetch_paginated(
        TEACHERS_URL,
        "teachers",
        per_page=200,
    )

    teachers_by_id = {
        t["id"]: t
        for t in all_teachers
        if not t.get("archived", False)
    }

    print(f"Active teachers, archived false: {len(teachers_by_id)}")

    print("Fetching classes...")

    all_classes = fetch_paginated(
        CLASSES_URL,
        "classes",
        per_page=200,
    )

    classes_filtered = [
        c for c in all_classes
        if c.get("program") in TARGET_CLASS_PROGRAMS
        and not c.get("archived", False)
    ]

    print(f"Classes after program filter and archived exclusion: {len(classes_filtered)}")

    tasks = []

    for cls in classes_filtered:
        class_id = cls.get("id")
        class_program = cls.get("program")

        if not class_id:
            continue

        if class_program not in terms_by_class_program:
            continue

        for term in terms_by_class_program[class_program]:
            tasks.append((cls, term))

    print(
        f"Starting {len(tasks)} class/term pulls for unenrolled students "
        f"with MAX_WORKERS={MAX_WORKERS}"
    )

    rows = []

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = [
            executor.submit(
                process_class_term,
                cls,
                term,
                teachers_by_id,
                mb_student_id_to_internal,
            )
            for cls, term in tasks
        ]

        completed = 0

        for future in as_completed(futures):
            completed += 1

            try:
                task_rows = future.result()
                rows.extend(task_rows)

                print(
                    f"Completed {completed}/{len(futures)} "
                    f"class/term pulls. Rows added: {len(task_rows)}"
                )

            except Exception as e:
                print(f"❌ Failed class/term pull {completed}/{len(futures)}: {e}")
                raise

    print(f"Total rows produced: {len(rows)}")

    df = pd.DataFrame(rows)

    preferred_order = [
        "academic_year_name",
        "term_id",
        "term_name",
        "unenrolled_only",
        "program",
        "year_level",
        "class_id",
        "class_name",
        "subject_name",
        "subject_group",
        "teacher_id",
        "teacher_name",
        "student_id_mb",
        "student_id_internal",
        "student_name",
        "term_grade_grade",
        "term_grade_percent",
        "term_grade_average_grade",
        "term_grade_rubrics_json",
    ]

    if df.empty:
        df = pd.DataFrame(columns=preferred_order)
    else:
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

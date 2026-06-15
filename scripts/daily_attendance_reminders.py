import os
import time
import requests
from datetime import datetime
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock

# =========================================================
# Environment Variables
# =========================================================

MB_CLIENT_ID = os.environ["MB_CLIENT_ID"]
MB_CLIENT_SECRET = os.environ["MB_CLIENT_SECRET"]
MB_TOKEN_URL = os.environ["MB_TOKEN_URL"]
MB_BASE_URL = os.environ["MB_BASE_URL"].rstrip("/")
MB_SCHOOL_URL = os.environ["MB_SCHOOL_URL"].rstrip("/")
PA_ATTENDANCE_REMINDER_URL = os.environ["PA_ATTENDANCE_REMINDER_URL"]

TARGET_DATE = os.environ.get("TARGET_DATE", "").strip()

# =========================================================
# Configuration
# =========================================================

ALLOWED_GRADES = {
    "Year 7",
    "Year 8",
    "Year 9",
    "Year 10",
    "Year 11",
    "Year 12",
    "Year 13",
}

CLASS_NAME_PREFIXES_TO_REMOVE = [
    "CAIE LS ",
    "CAIE IGCSE ",
    "IB DP ",
    "HS ",
]

PER_PAGE = int(os.environ.get("PER_PAGE", "500"))
MIN_SECONDS_BETWEEN_REQUESTS = float(os.environ.get("MIN_SECONDS_BETWEEN_REQUESTS", "0.35"))
MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "6"))
WORKERS = int(os.environ.get("WORKERS", "1"))

RETRYABLE_STATUS = {429, 500, 502, 503, 504}

ACCESS_TOKEN = None
TOKEN_EXPIRES_AT = 0.0
LAST_REQUEST_TS = 0.0

TOKEN_LOCK = Lock()
REQUEST_LOCK = Lock()

# =========================================================
# Helpers
# =========================================================

def clean_class_name(class_name):
    cleaned_name = class_name.strip()

    for prefix in CLASS_NAME_PREFIXES_TO_REMOVE:
        if cleaned_name.startswith(prefix):
            cleaned_name = cleaned_name[len(prefix):].strip()
            break

    return cleaned_name


def throttle():
    global LAST_REQUEST_TS

    with REQUEST_LOCK:
        now = time.time()
        elapsed = now - LAST_REQUEST_TS

        if elapsed < MIN_SECONDS_BETWEEN_REQUESTS:
            time.sleep(MIN_SECONDS_BETWEEN_REQUESTS - elapsed)

        LAST_REQUEST_TS = time.time()


# =========================================================
# Date Handling
# =========================================================

if TARGET_DATE:
    target_date = TARGET_DATE
else:
    target_date = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")

formatted_email_date = datetime.strptime(
    target_date,
    "%Y-%m-%d"
).strftime("%A, %-d %B, %Y")

print(f"Target attendance date: {target_date}")

# =========================================================
# OAuth Token
# =========================================================

def get_access_token():
    global ACCESS_TOKEN
    global TOKEN_EXPIRES_AT

    with TOKEN_LOCK:
        now = time.time()

        if ACCESS_TOKEN and now < (TOKEN_EXPIRES_AT - 60):
            return ACCESS_TOKEN

        response = requests.post(
            MB_TOKEN_URL,
            data={
                "grant_type": "client_credentials",
                "client_id": MB_CLIENT_ID,
                "client_secret": MB_CLIENT_SECRET,
                "school_url": MB_SCHOOL_URL,
            },
            headers={
                "Content-Type": "application/x-www-form-urlencoded"
            },
            timeout=60
        )

        response.raise_for_status()
        data = response.json()

        ACCESS_TOKEN = data["access_token"]
        TOKEN_EXPIRES_AT = now + int(data.get("expires_in", 3600))

        print("Access token refreshed.")

        return ACCESS_TOKEN


def get_headers():
    return {
        "Authorization": f"Bearer {get_access_token()}",
        "Content-Type": "application/json"
    }


# =========================================================
# Request Helpers
# =========================================================

def request_get(endpoint, params=None, timeout=60):
    global ACCESS_TOKEN
    global TOKEN_EXPIRES_AT

    params = params or {}
    url = f"{MB_BASE_URL}{endpoint}"

    for attempt in range(1, MAX_RETRIES + 1):
        throttle()

        response = requests.get(
            url,
            headers=get_headers(),
            params=params,
            timeout=timeout
        )

        if response.status_code == 401 and attempt < MAX_RETRIES:
            print("HTTP 401 received. Refreshing token and retrying...")

            with TOKEN_LOCK:
                ACCESS_TOKEN = None
                TOKEN_EXPIRES_AT = 0.0

            time.sleep(1)
            continue

        if response.status_code in RETRYABLE_STATUS:
            if attempt >= MAX_RETRIES:
                raise RuntimeError(
                    f"Max retries exceeded for {url} "
                    f"(status {response.status_code}): {response.text[:1000]}"
                )

            wait = min(30, 1.5 * (2 ** (attempt - 1)))
            print(
                f"Retryable HTTP {response.status_code} on {url} "
                f"(attempt {attempt}/{MAX_RETRIES}). Sleeping {wait:.1f}s"
            )
            time.sleep(wait)
            continue

        response.raise_for_status()
        return response.json()

    raise RuntimeError(f"Exceeded retries for {url}")


def get_paginated_results(endpoint, root_key):
    results = []
    current_page = 1
    total_pages = 1

    while current_page <= total_pages:
        data = request_get(
            endpoint,
            params={
                "page": current_page,
                "per_page": PER_PAGE
            }
        )

        results.extend(data.get(root_key, []))

        meta = data.get("meta", {})
        total_pages = meta.get("total_pages", 1)

        print(f"{root_key}: page {current_page}/{total_pages}")

        current_page += 1

    return results

# =========================================================
# Get Teachers
# =========================================================

print("Getting teachers...")

teachers = get_paginated_results(
    endpoint="/teachers",
    root_key="teachers"
)

teachers_by_id = {}

for teacher in teachers:
    if teacher.get("archived") is True:
        continue

    teachers_by_id[teacher["id"]] = {
        "email": teacher.get("email", "").strip().lower(),
        "name": (
            f"{teacher.get('first_name', '').strip()} "
            f"{teacher.get('last_name', '').strip()}"
        ).strip()
    }

print(f"Active teachers loaded: {len(teachers_by_id)}")

# =========================================================
# Get Classes
# =========================================================

print("Getting classes...")

classes = get_paginated_results(
    endpoint="/classes",
    root_key="classes"
)

filtered_classes = [
    c for c in classes
    if c.get("grade") in ALLOWED_GRADES
]

print(f"Filtered classes (Y7-Y13): {len(filtered_classes)}")

# =========================================================
# Attendance Check
# =========================================================

def check_class_attendance(class_record):
    class_id = class_record["id"]
    raw_class_name = class_record["name"]
    display_class_name = clean_class_name(raw_class_name)

    attendance_url = (
        f"{MB_SCHOOL_URL}"
        f"/teacher/classes/{class_id}"
        f"/attendance/marks?date={target_date}"
    )

    attendance_endpoint = (
        f"/classes/{class_id}"
        f"/attendance/date/{target_date}"
    )

    result = {
        "class_id": class_id,
        "raw_class_name": raw_class_name,
        "display_class_name": display_class_name,
        "attendance_url": attendance_url,
        "checked": 0,
        "missing_attendance": 0,
        "skipped_bad_request": 0,
        "other_error": 0,
        "teacher_items": []
    }

    try:
        attendance_data = request_get(attendance_endpoint)
        students = attendance_data.get("students", [])

        result["checked"] = 1
        has_missing_attendance = False

        for student in students:
            attendance = student.get("attendance", {})

            if not attendance:
                continue

            for period_data in attendance.values():
                category = period_data.get("category", {})

                if category.get("status") == -1:
                    has_missing_attendance = True
                    break

            if has_missing_attendance:
                break

        if not has_missing_attendance:
            return result

        result["missing_attendance"] = 1

        valid_teacher_ids = [
            t["teacher_id"]
            for t in class_record.get("teachers", [])
            if t.get("show_on_reports") is True
        ]

        for teacher_id in valid_teacher_ids:
            teacher_info = teachers_by_id.get(teacher_id)

            if not teacher_info:
                continue

            teacher_email = teacher_info["email"]
            teacher_name = teacher_info["name"]

            if not teacher_email:
                continue

            result["teacher_items"].append({
                "teacher_name": teacher_name,
                "teacher_email": teacher_email,
                "class_id": class_id,
                "class_name": display_class_name,
                "raw_class_name": raw_class_name,
                "attendance_url": attendance_url
            })

        print(f"Missing attendance found: {raw_class_name}")
        return result

    except requests.exceptions.HTTPError as e:
        status_code = e.response.status_code if e.response is not None else "unknown"

        if status_code == 400:
            result["skipped_bad_request"] = 1
            print(
                f"Skipping class with unsupported attendance lookup: "
                f"{class_id} ({raw_class_name})"
            )
        else:
            result["other_error"] = 1
            print(
                f"Error checking attendance for class "
                f"{class_id} ({raw_class_name}): {str(e)}"
            )

        return result

    except Exception as e:
        result["other_error"] = 1
        print(
            f"Unexpected error checking attendance for class "
            f"{class_id} ({raw_class_name}): {str(e)}"
        )

        return result


teacher_notifications = {}

classes_checked = 0
classes_with_missing_attendance = 0
classes_skipped_bad_request = 0
classes_with_other_errors = 0

total_classes = len(filtered_classes)

if WORKERS <= 1:
    print("Checking attendance with 1 worker...")

    attendance_results = []

    for idx, class_record in enumerate(filtered_classes, start=1):
        print(f"[{idx}/{total_classes}] Checking attendance: class_id={class_record['id']}")
        attendance_results.append(check_class_attendance(class_record))

else:
    print(f"Checking attendance with {WORKERS} workers...")

    attendance_results = []

    with ThreadPoolExecutor(max_workers=WORKERS) as executor:
        future_to_class_id = {
            executor.submit(check_class_attendance, class_record): class_record["id"]
            for class_record in filtered_classes
        }

        completed = 0

        for future in as_completed(future_to_class_id):
            completed += 1
            class_id = future_to_class_id[future]

            result = future.result()
            attendance_results.append(result)

            print(f"[{completed}/{total_classes}] Completed attendance check: class_id={class_id}")

for result in attendance_results:
    classes_checked += result["checked"]
    classes_with_missing_attendance += result["missing_attendance"]
    classes_skipped_bad_request += result["skipped_bad_request"]
    classes_with_other_errors += result["other_error"]

    for item in result["teacher_items"]:
        teacher_email = item["teacher_email"]

        if teacher_email not in teacher_notifications:
            teacher_notifications[teacher_email] = {
                "teacher_name": item["teacher_name"],
                "teacher_email": teacher_email,
                "classes": []
            }

        existing_class_ids = {
            c["class_id"]
            for c in teacher_notifications[teacher_email]["classes"]
        }

        if item["class_id"] not in existing_class_ids:
            teacher_notifications[teacher_email]["classes"].append({
                "class_id": item["class_id"],
                "class_name": item["class_name"],
                "raw_class_name": item["raw_class_name"],
                "attendance_url": item["attendance_url"]
            })

# =========================================================
# Build Email Payloads
# =========================================================

notifications_payload = []

for teacher_email, teacher_data in teacher_notifications.items():
    class_links_html = ""

    for class_item in sorted(
        teacher_data["classes"],
        key=lambda x: x["class_name"]
    ):
        class_links_html += (
            f'<li style="margin-bottom: 8px;">'
            f'<a href="{class_item["attendance_url"]}" '
            f'style="color: #1f4e79; text-decoration: underline; '
            f'font-weight: 600;">'
            f'{class_item["class_name"]}'
            f'</a>'
            f'</li>'
        )

    html_body = f"""
    <div style="font-family: Arial, sans-serif; color: #222; line-height: 1.5; font-size: 14px;">
        <div style="max-width: 680px; border: 1px solid #ddd; border-radius: 12px; overflow: hidden; background-color: #ffffff;">
            
            <div style="background-color: #1f4e79; color: #ffffff; padding: 14px 18px;">
                <div style="font-size: 18px; font-weight: 600;">
                    Daily Attendance Reminder
                </div>
                <div style="font-size: 13px; margin-top: 4px; opacity: 0.95;">
                    {formatted_email_date}
                </div>
            </div>

            <div style="padding: 18px;">
                <p style="margin-top: 0; margin-bottom: 14px;">
                    Please make sure to record attendance for the following classes:
                </p>

                <div style="background-color: #f7f9fb; border: 1px solid #e1e5ea; border-radius: 10px; padding: 12px 16px;">
                    <ul style="margin: 0; padding-left: 20px;">
                        {class_links_html}
                    </ul>
                </div>

                <p style="margin-top: 16px; color: #b00020; font-size: 13px; line-height: 1.45;">
                    This reminder may include classes currently on study leave or exam leave.
                    No further action is required for those classes.
                </p>
            </div>
        </div>
    </div>
    """

    notifications_payload.append({
        "teacher_name": teacher_data["teacher_name"],
        "teacher_email": teacher_email,
        "subject": f"Attendance Reminder - {formatted_email_date}",
        "html_body": html_body
    })

# =========================================================
# Final Payload
# =========================================================

final_payload = {
    "success": True,
    "run_date": target_date,
    "summary": {
        "classes_checked": classes_checked,
        "classes_with_missing_attendance": classes_with_missing_attendance,
        "teachers_to_notify": len(notifications_payload),
        "classes_skipped_bad_request": classes_skipped_bad_request,
        "classes_with_other_errors": classes_with_other_errors
    },
    "notifications": notifications_payload
}

print("Summary:")
print(final_payload["summary"])

# =========================================================
# Send to Power Automate
# =========================================================

response = requests.post(
    PA_ATTENDANCE_REMINDER_URL,
    json=final_payload,
    timeout=60
)

print(f"Power Automate response status: {response.status_code}")
print(f"Power Automate response body: {response.text[:500]}")

response.raise_for_status()

print("Payload successfully sent to Power Automate.")

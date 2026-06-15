import json
import os
import time
import requests
from collections import defaultdict

MB_CLIENT_ID = os.environ["MB_CLIENT_ID"]
MB_CLIENT_SECRET = os.environ["MB_CLIENT_SECRET"]
MB_TOKEN_URL = os.environ["MB_TOKEN_URL"]
MB_BASE_URL = os.environ["MB_BASE_URL"].rstrip("/")

SHAREPOINT_ITEM_ID = os.environ.get("SHAREPOINT_ITEM_ID", "")
TARGET_DATE = os.environ["TARGET_DATE"]
PERIOD = os.environ["PERIOD"]
STUDENT_ROSTER_JSON = os.environ["STUDENT_ROSTER_JSON"]

REQUEST_DELAY_SECONDS = 0.35
MAX_RETRIES = 3

MB_PERIOD_MAP = {
    "Period 1": 2,
    "Period 2": 3,
    "Period 3": 4,
    "Period 4": 5,
    "Period 5": 7,
    "Period 6": 8,
}

STATUS_MAP = {
    "Absent": 0,
    "Present": 1,
    "Late": 2,
    "Early Leave": 14,
}

SKIP_EXISTING_MB_STATUS_CODES = {16}

CLASS_ATTENDANCE_NOTES = "Marked from cover attendance"
HOMEROOM_ATTENDANCE_NOTES = "Marked from cover homeroom attendance"

ACCESS_TOKEN = None
TOKEN_CREATED_AT = 0


def retry_request(method, url, **kwargs):
    last_exception = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = requests.request(
                method,
                url,
                timeout=60,
                **kwargs
            )

            if response.status_code >= 500:
                raise requests.exceptions.HTTPError(
                    f"Server error: {response.status_code}",
                    response=response
                )

            return response

        except Exception as e:
            last_exception = e
            print(f"Request failed (attempt {attempt}/{MAX_RETRIES}): {str(e)}")

            if attempt < MAX_RETRIES:
                sleep_seconds = 2 ** attempt
                print(f"Retrying in {sleep_seconds} seconds...")
                time.sleep(sleep_seconds)

    raise last_exception


def get_access_token():
    response = retry_request(
        "POST",
        MB_TOKEN_URL,
        json={
            "grant_type": "client_credentials",
            "client_id": MB_CLIENT_ID,
            "client_secret": MB_CLIENT_SECRET
        },
        headers={
            "Content-Type": "application/json"
        }
    )

    response.raise_for_status()
    return response.json()["access_token"]


def refresh_access_token():
    global ACCESS_TOKEN
    global TOKEN_CREATED_AT

    ACCESS_TOKEN = get_access_token()
    TOKEN_CREATED_AT = time.time()

    print("Access token refreshed.")


def get_headers():
    if ACCESS_TOKEN is None or time.time() - TOKEN_CREATED_AT > 3000:
        refresh_access_token()

    return {
        "Authorization": f"Bearer {ACCESS_TOKEN}",
        "Content-Type": "application/json",
        "Accept": "*/*"
    }


def normalize_status(raw_status):
    if raw_status is None:
        return ""

    return str(raw_status).strip()


def load_students():
    students = json.loads(STUDENT_ROSTER_JSON)

    if isinstance(students, dict) and isinstance(students.get("body"), list):
        students = students["body"]

    if not isinstance(students, list):
        raise ValueError("STUDENT_ROSTER_JSON must be a list or an object with a body array.")

    return students


def process_homeroom(students):
    print("Processing Homeroom attendance")
    total_written = 0

    for student in students:
        if not isinstance(student, dict):
            print(f"Skipping malformed student row: {student}")
            continue

        mb_student_id = str(student.get("MBStudentID", "")).strip()
        student_name = student.get("StudentName", "Unknown Student")
        raw_status = normalize_status(student.get("Status"))

        if not mb_student_id:
            print(f"Skipping {student_name}: missing MBStudentID")
            continue

        if not raw_status:
            print(f"Skipping {student_name}: blank status")
            continue

        if raw_status not in STATUS_MAP:
            print(f"Skipping {student_name}: unsupported status '{raw_status}'")
            continue

        status_code = STATUS_MAP[raw_status]

        url = f"{MB_BASE_URL}/students/{mb_student_id}/set_homeroom_attendance"

        payload = {
            "date": TARGET_DATE,
            "status": status_code,
            "notes": HOMEROOM_ATTENDANCE_NOTES
        }

        print(f"Writing Homeroom attendance: {student_name} -> {raw_status} ({status_code})")

        response = retry_request(
            "PUT",
            url,
            headers=get_headers(),
            json=payload
        )

        response.raise_for_status()

        total_written += 1
        time.sleep(REQUEST_DELAY_SECONDS)

    return total_written


def process_class_period(students):
    if PERIOD not in MB_PERIOD_MAP:
        raise ValueError(f"Unsupported period: {PERIOD}")

    mb_period = MB_PERIOD_MAP[PERIOD]

    print(f"SharePoint Item ID: {SHAREPOINT_ITEM_ID}")
    print(f"Target Date: {TARGET_DATE}")
    print(f"Period: {PERIOD}")
    print(f"MB Period: {mb_period}")

    course_groups = defaultdict(list)

    for student in students:
        if not isinstance(student, dict):
            print(f"Skipping malformed student row: {student}")
            continue

        course_id = str(student.get("MBCourseCode", "")).strip()

        if not course_id:
            continue

        course_groups[course_id].append(student)

    print(f"Courses detected: {len(course_groups)}")

    total_safe_attendance_records = 0

    for course_id, course_students in course_groups.items():
        print("=" * 60)
        print(f"Processing course: {course_id}")
        print("=" * 60)

        attendance_url = (
            f"{MB_BASE_URL}"
            f"/classes/{course_id}"
            f"/attendance/date/{TARGET_DATE}"
        )

        response = retry_request(
            "GET",
            attendance_url,
            headers=get_headers()
        )

        response.raise_for_status()

        current_attendance = response.json()
        current_students = current_attendance.get("students", [])

        current_students_by_id = {
            str(student.get("id")): student
            for student in current_students
        }

        print(f"Current MB students loaded: {len(current_students_by_id)}")

        safe_attendances = []

        for student in course_students:
            mb_student_id = str(student.get("MBStudentID", "")).strip()
            student_name = student.get("StudentName", "Unknown Student")
            raw_status = normalize_status(student.get("Status"))

            if not mb_student_id:
                print(f"Skipping {student_name}: missing MBStudentID")
                continue

            if not raw_status:
                print(f"Skipping {student_name}: blank status")
                continue

            if raw_status not in STATUS_MAP:
                print(f"Skipping {student_name}: unsupported status '{raw_status}'")
                continue

            status_code = STATUS_MAP[raw_status]

            current_mb_student = current_students_by_id.get(mb_student_id)

            if not current_mb_student:
                print(f"Skipping {student_name}: student not found in MB attendance")
                continue

            current_period_data = (
                current_mb_student
                .get("attendance", {})
                .get(str(mb_period), {})
            )

            existing_status = (
                current_period_data
                .get("category", {})
                .get("status")
            )

            if existing_status in SKIP_EXISTING_MB_STATUS_CODES:
                print(
                    f"Skipping {student_name}: existing protected MB status {existing_status}"
                )
                continue

            attendance_record = {
                "student_id": int(mb_student_id),
                "date": TARGET_DATE,
                "period": mb_period,
                "status": status_code,
                "notes": CLASS_ATTENDANCE_NOTES
            }

            safe_attendances.append(attendance_record)

            print(
                f"Prepared attendance write: "
                f"{student_name} -> {raw_status} ({status_code})"
            )

        if not safe_attendances:
            print("No safe attendance records to write.")
            continue

        put_url = (
            f"{MB_BASE_URL}"
            f"/classes/{course_id}"
            f"/attendance"
        )

        payload = {
            "attendances": safe_attendances
        }

        print(f"Writing {len(safe_attendances)} attendance records...")

        put_response = retry_request(
            "PUT",
            put_url,
            headers=get_headers(),
            json=payload
        )

        put_response.raise_for_status()

        total_safe_attendance_records += len(safe_attendances)

        print(f"Attendance successfully written for course {course_id}")

        time.sleep(REQUEST_DELAY_SECONDS)

    return total_safe_attendance_records


def main():
    refresh_access_token()

    students = load_students()

    if not students:
        print("No students found in roster.")
        raise SystemExit(0)

    print(f"Students loaded: {len(students)}")
    print(f"Period: {PERIOD}")

    if PERIOD == "Homeroom":
        total_written = process_homeroom(students)
    else:
        total_written = process_class_period(students)

    print("=" * 60)
    print("Attendance writeback complete.")
    print(f"Total attendance records written: {total_written}")
    print("=" * 60)


if __name__ == "__main__":
    main()

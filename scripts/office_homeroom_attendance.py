import os
import sys
import time
from datetime import datetime, timedelta
from typing import Any, Dict

import requests


def required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()

    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")

    return value


def get_base_url() -> str:
    return required_env("MB_BASE_URL").rstrip("/")


def get_token_url() -> str:
    return required_env("MB_TOKEN_URL")


def get_access_token() -> str:
    response = requests.post(
        get_token_url(),
        data={
            "grant_type": "client_credentials",
            "client_id": required_env("MB_CLIENT_ID"),
            "client_secret": required_env("MB_CLIENT_SECRET"),
        },
        timeout=60,
    )

    if response.status_code >= 400:
        raise RuntimeError(
            f"Failed to get ManageBac access token. "
            f"Status: {response.status_code}. Response: {response.text}"
        )

    token = response.json().get("access_token")

    if not token:
        raise RuntimeError(f"No access_token found in token response: {response.text}")

    return token


def mb_put(path: str, token: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    url = f"{get_base_url()}{path}"

    for attempt in range(1, 6):
        response = requests.put(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "*/*",
            },
            json=payload,
            timeout=60,
        )

        if response.status_code == 429 or response.status_code >= 500:
            wait_seconds = min(60, attempt * 5)
            print(
                f"Temporary ManageBac error. "
                f"Status: {response.status_code}. "
                f"Attempt {attempt}/5. Waiting {wait_seconds}s..."
            )
            time.sleep(wait_seconds)
            continue

        if response.status_code >= 400:
            raise RuntimeError(
                f"ManageBac PUT failed for {path}. "
                f"URL: {url}. "
                f"Status: {response.status_code}. Response: {response.text}"
            )

        if response.text.strip():
            return response.json()

        return {}

    raise RuntimeError(f"ManageBac PUT failed after retries for {path}")


def parse_status_mb_code(value: str) -> int:
    return int(float(value.strip()))


def daterange(start_date: datetime, end_date: datetime):
    current_date = start_date

    while current_date <= end_date:
        yield current_date
        current_date += timedelta(days=1)


def main() -> None:
    sharepoint_item_id = required_env("SHAREPOINT_ITEM_ID")
    student_id = required_env("STUDENT_ID")
    status_mb_code = parse_status_mb_code(required_env("STATUS_MB_CODE"))
    start_date_str = required_env("START_DATE")
    end_date_str = required_env("END_DATE")
    attendance_notes = os.environ.get("ATTENDANCE_NOTES", "").strip()

    print(f"Processing SharePoint item: {sharepoint_item_id}")
    print(f"Student ID: {student_id}")
    print(f"Status MB Code: {status_mb_code}")
    print(f"Date range: {start_date_str} → {end_date_str}")

    start_date = datetime.strptime(start_date_str, "%Y-%m-%d")
    end_date = datetime.strptime(end_date_str, "%Y-%m-%d")

    if end_date < start_date:
        raise RuntimeError("END_DATE cannot be earlier than START_DATE")

    token = get_access_token()

    total_days = 0

    for current_date in daterange(start_date, end_date):
        formatted_date = current_date.strftime("%Y-%m-%d")

        payload = {
            "date": formatted_date,
            "status": status_mb_code,
            "notes": attendance_notes,
        }

        print(f"Writing homeroom attendance for {formatted_date}")

        mb_put(
            f"/students/{student_id}/set_homeroom_attendance",
            token,
            payload,
        )

        total_days += 1
        time.sleep(0.35)

    print(
        f"Successfully completed homeroom attendance writeback "
        f"for {total_days} day(s)."
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

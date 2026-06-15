import base64
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import pandas as pd
import requests


PROGRAM_CODE = "diploma"
OUTPUT_PATH = Path("academic_calendar.parquet")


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


def mb_get(path: str, token: str) -> Dict[str, Any]:
    url = f"{get_base_url()}{path}"

    for attempt in range(1, 6):
        response = requests.get(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "*/*",
            },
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
                f"ManageBac GET failed for {path}. "
                f"URL: {url}. "
                f"Status: {response.status_code}. Response: {response.text}"
            )

        return response.json()

    raise RuntimeError(f"ManageBac GET failed after retries for {path}")


def find_academic_year_id(data: Dict[str, Any], academic_year_name: str) -> int:
    academic_years = (
        data.get("academic_years", {})
        .get(PROGRAM_CODE, {})
        .get("academic_years", [])
    )

    for academic_year in academic_years:
        if str(academic_year.get("name", "")).strip() == academic_year_name:
            academic_year_id = academic_year.get("id")

            if academic_year_id is None:
                raise RuntimeError(
                    f"Matched academic year '{academic_year_name}', but it has no id."
                )

            return int(academic_year_id)

    available_names = [
        str(academic_year.get("name", "")).strip()
        for academic_year in academic_years
        if academic_year.get("name")
    ]

    raise RuntimeError(
        f"Could not find diploma academic year named '{academic_year_name}'. "
        f"Available diploma academic years: {available_names}"
    )


def build_calendar_dataframe(calendar_data: Dict[str, Any]) -> pd.DataFrame:
    dates = calendar_data.get("calendar", {}).get("dates", [])

    rows: List[Dict[str, Any]] = []

    for item in dates:
        date_value = item.get("date")
        rotation_day = item.get("rotation_day")

        if not date_value:
            continue

        rows.append(
            {
                "date": date_value,
                "rotation_day": rotation_day,
            }
        )

    if not rows:
        raise RuntimeError("No calendar dates were returned from ManageBac.")

    df = pd.DataFrame(rows)

    df["date"] = pd.to_datetime(df["date"]).dt.date
    df["rotation_day"] = pd.to_numeric(
        df["rotation_day"],
        errors="coerce",
    ).astype("Int64")

    df = df[["date", "rotation_day"]]
    df = df.drop_duplicates(subset=["date"])
    df = df.sort_values("date").reset_index(drop=True)

    return df


def write_parquet(df: pd.DataFrame) -> None:
    df.to_parquet(OUTPUT_PATH, index=False)
    print(f"Wrote {len(df)} rows to {OUTPUT_PATH}")


def send_to_power_automate() -> None:
    flow_url = required_env("PA_ACADEMIC_CALENDAR_FLOW_URL")

    with OUTPUT_PATH.open("rb") as file:
        file_content_base64 = base64.b64encode(file.read()).decode("utf-8")

    payload = {
        "fileName": OUTPUT_PATH.name,
        "fileContentBase64": file_content_base64,
    }

    response = requests.post(
        flow_url,
        json=payload,
        timeout=120,
    )

    if response.status_code >= 400:
        raise RuntimeError(
            f"Power Automate callback failed. "
            f"Status: {response.status_code}. Response: {response.text}"
        )

    print("Sent parquet file content to Power Automate.")


def main() -> None:
    academic_year_name = required_env("MB_ACADEMIC_YEAR_NAME")

    print(f"Refreshing academic calendar for: {academic_year_name}")

    token = get_access_token()

    academic_years_data = mb_get("/school/academic-years", token)

    academic_year_id = find_academic_year_id(
        academic_years_data,
        academic_year_name,
    )

    print(f"Matched diploma academic year ID: {academic_year_id}")

    calendar_data = mb_get(
        f"/school/programs/{PROGRAM_CODE}/academic-years/{academic_year_id}/calendar",
        token,
    )

    df = build_calendar_dataframe(calendar_data)

    write_parquet(df)

    send_to_power_automate()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

import os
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
BEHAVIOUR_NOTES_URL = f"{BASE_URL}/behavior/notes"

MIN_SECONDS_BETWEEN_REQUESTS = float(
    os.getenv("MIN_SECONDS_BETWEEN_REQUESTS", "0.35")
)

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


# --- Main --------------------------------------------------------------------

def main():
    all_notes = []
    page = 1

    while True:
        params = {
            "page": page,
            "per_page": PER_PAGE,
        }

        data = request_get(BEHAVIOUR_NOTES_URL, params=params)

        notes = data.get("behavior_notes", []) or []
        meta = data.get("meta", {}) or {}

        if not notes:
            break

        all_notes.extend(notes)

        current_page = meta.get("current_page", page)
        total_pages = meta.get("total_pages")
        api_per_page = meta.get("per_page")

        print(
            f"Fetched page {current_page} with {len(notes)} notes "
            f"(requested_per_page={PER_PAGE}, api_per_page={api_per_page}, total_pages={total_pages})"
        )

        if total_pages is not None and current_page >= total_pages:
            break

        page += 1

    df = pd.DataFrame(all_notes)

    # --- Filter to Secondary only (Year 7-13) --------------------------------

    secondary_years = {
        "Year 7",
        "Year 8",
        "Year 9",
        "Year 10",
        "Year 11",
        "Year 12",
        "Year 13",
    }

    if "grade" in df.columns:
        df = df[df["grade"].isin(secondary_years)]

    print(f"Remaining secondary behaviour notes: {len(df)}")

    df.to_parquet("output.parquet", index=False)

    print("✅ Parquet file created:", os.path.abspath("output.parquet"))
    print("Total notes:", len(df))


if __name__ == "__main__":
    main()

import csv
import html
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set

import requests
from bs4 import BeautifulSoup


MB_TOKEN_URL = os.environ["MB_TOKEN_URL"]
MB_BASE_URL = os.environ["MB_BASE_URL"].rstrip("/")
MB_SCHOOL_URL = os.environ["MB_SCHOOL_URL"].rstrip("/")
MB_CLIENT_ID = os.environ["MB_CLIENT_ID"]
MB_CLIENT_SECRET = os.environ["MB_CLIENT_SECRET"]

PA_BEHAVIOUR_PARENT_NOTIFICATION_FLOW_URL = os.environ[
    "PA_BEHAVIOUR_PARENT_NOTIFICATION_FLOW_URL"
]

MB_ACADEMIC_YEAR_NAME = os.environ.get("MB_ACADEMIC_YEAR_NAME", "").strip()

LEADER_CONTACTS_CSV = os.environ.get(
    "LEADER_CONTACTS_CSV",
    "config/leader_contacts.csv"
)

PARENT_MESSAGE_LOG_PATH = os.environ.get(
    "PARENT_MESSAGE_LOG_PATH",
    "config/parent_message_logs.csv",
)

REQUEST_TIMEOUT = 45
PER_PAGE = 500
TARGET_NEXT_STEP = "send message to parents (admin only)"


def log(message: str) -> None:
    print(f"[behaviour-parent-notifications] {message}", flush=True)


def normalize_email(value: Optional[str]) -> str:
    return (value or "").strip().lower()


def get_modified_since() -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=72)).isoformat()


def load_sent_note_ids(csv_path: str) -> Set[str]:
    sent_note_ids: Set[str] = set()

    if not os.path.exists(csv_path):
        log(f"Message log not found at {csv_path}. Treating all notes as unsent.")
        return sent_note_ids

    with open(csv_path, newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)

        for row in reader:
            note_id = str(row.get("note_id", "")).strip()
            if note_id:
                sent_note_ids.add(note_id)

    log(f"Loaded {len(sent_note_ids)} sent note IDs from {csv_path}")
    return sent_note_ids


def get_access_token() -> str:
    log("Getting ManageBac OAuth access token")

    response = requests.post(
        MB_TOKEN_URL,
        headers={"content-type": "application/json"},
        json={
            "grant_type": "client_credentials",
            "client_id": MB_CLIENT_ID,
            "client_secret": MB_CLIENT_SECRET,
        },
        timeout=REQUEST_TIMEOUT,
    )

    response.raise_for_status()

    token = response.json().get("access_token")

    if not token:
        raise RuntimeError("ManageBac token response did not include access_token")

    return token


def mb_headers(access_token: str) -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }


def get_paginated(
    access_token: str,
    endpoint: str,
    root_key: str,
    params: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:

    params = dict(params or {})
    params.setdefault("per_page", PER_PAGE)

    items = []
    page = 1

    while True:
        params["page"] = page
        log(f"GET {endpoint}, page {page}")

        response = requests.get(
            f"{MB_BASE_URL}{endpoint}",
            headers=mb_headers(access_token),
            params=params,
            timeout=REQUEST_TIMEOUT,
        )

        response.raise_for_status()

        payload = response.json()
        page_items = payload.get(root_key, [])

        if not isinstance(page_items, list):
            raise RuntimeError(f"Expected {root_key} to be a list from {endpoint}")

        items.extend(page_items)

        total_pages = int(payload.get("meta", {}).get("total_pages") or 1)

        if page >= total_pages:
            break

        page += 1

    log(f"Fetched {len(items)} records from {endpoint}")
    return items


def absolute_mb_url(url: str) -> str:
    if not url:
        return ""

    url = url.strip()

    if url.startswith(("http://", "https://")):
        return url

    if url.startswith("/"):
        return f"{MB_SCHOOL_URL}{url}"

    return url


def clean_attachment_name(raw_name: str) -> str:
    name = (raw_name or "").strip()

    return re.sub(
        r"\s*\d+(?:\.\d+)?\s*(KB|MB|GB)\s*$",
        "",
        name,
        flags=re.IGNORECASE,
    ).strip()


def extract_attachments(raw_html: str) -> List[Dict[str, str]]:
    soup = BeautifulSoup(raw_html or "", "html.parser")
    attachments = []

    for link in soup.find_all("a"):
        href = link.get("href")

        if href and "/attachments" in href:
            raw_name = (
                link.get("data-name")
                or link.get_text(" ", strip=True)
                or "Attachment"
            )

            attachments.append({
                "type": "file",
                "name": clean_attachment_name(raw_name),
                "url": absolute_mb_url(href),
            })

    for img in soup.find_all("img"):
        src = img.get("src")

        if src and "/attachments" in src:
            attachments.append({
                "type": "image",
                "name": img.get("alt") or "Image attachment",
                "url": absolute_mb_url(src),
            })

    return attachments


def clean_note_html(raw_html: str) -> str:
    soup = BeautifulSoup(raw_html or "", "html.parser")

    for tag in soup.find_all(["a", "img"]):
        if tag.has_attr("href"):
            tag["href"] = absolute_mb_url(tag["href"])

        if tag.has_attr("src"):
            tag["src"] = absolute_mb_url(tag["src"])

    for link in soup.find_all("a"):
        href = link.get("href", "")

        if "/attachments" not in href:
            continue

        for size_span in link.select(".fr-file-size"):
            size_span.decompose()

        link.decompose()

    return str(soup)


def build_attachments_html(attachments: List[Dict[str, str]]) -> str:
    file_attachments = [
        attachment
        for attachment in attachments
        if attachment.get("type") == "file"
        and attachment.get("url")
    ]

    if not file_attachments:
        return ""

    items = []

    for attachment in file_attachments:
        name = html.escape(attachment.get("name") or "Attachment")
        url = html.escape(attachment.get("url") or "#")

        items.append(
            f'<li style="margin-bottom:6px;">'
            f'<a href="{url}" '
            f'style="color:#0563C1; text-decoration:underline;">'
            f'{name}'
            f'</a>'
            f'</li>'
        )

    return f"""
<div style="margin-top:16px; font-family:Arial, sans-serif;">
  <p style="margin:0 0 6px 0;"><b>Attachments</b></p>
  <ul style="margin-top:0; padding-left:20px;">
    {''.join(items)}
  </ul>
</div>
""".strip()


def load_leader_contacts() -> Dict[str, Dict[str, Any]]:
    leaders_by_email = {}

    with open(LEADER_CONTACTS_CSV, newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)

        for row in reader:
            if (
                MB_ACADEMIC_YEAR_NAME
                and row.get("academic_year", "").strip() != MB_ACADEMIC_YEAR_NAME
            ):
                continue

            email = normalize_email(row.get("email"))

            if not email:
                continue

            leaders_by_email[email] = {
                "name": row.get("name", "").strip(),
                "email": email,
                "job_title": row.get("job_title", "").strip(),
            }

    log(f"Loaded {len(leaders_by_email)} authorized leader contacts")
    return leaders_by_email


def build_teacher_index(teachers: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    index = {}

    for teacher in teachers:
        teacher_id = str(teacher.get("id", "")).strip()

        if teacher_id:
            index[teacher_id] = teacher

    return index


def build_student_index(students: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    index = {}

    for student in students:
        student_id = str(student.get("student_id", "")).strip()

        if student_id:
            index[student_id] = student

    return index


def build_parent_index(parents: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    index = {}

    for parent in parents:
        parent_id = str(parent.get("id", "")).strip()

        if parent_id:
            index[parent_id] = parent

    return index


def teacher_email(teacher: Optional[Dict[str, Any]]) -> str:
    return normalize_email((teacher or {}).get("email"))


def teacher_name(teacher: Optional[Dict[str, Any]]) -> str:
    if not teacher:
        return ""

    full = (
        f"{teacher.get('first_name', '')} "
        f"{teacher.get('last_name', '')}"
    ).strip()

    return full or teacher.get("name", "") or teacher.get("full_name", "")


def parent_email(parent: Optional[Dict[str, Any]]) -> str:
    return normalize_email((parent or {}).get("email"))


def parent_name(parent: Optional[Dict[str, Any]]) -> str:
    if not parent:
        return ""

    full = (
        f"{parent.get('first_name', '')} "
        f"{parent.get('last_name', '')}"
    ).strip()

    return full or parent.get("name", "") or parent.get("full_name", "")


def student_parent_ids(student: Dict[str, Any]) -> List[str]:
    raw = student.get("parent_ids") or []

    if isinstance(raw, list):
        return [
            str(parent_id).strip()
            for parent_id in raw
            if str(parent_id).strip()
        ]

    if isinstance(raw, str):
        return [
            parent_id.strip()
            for parent_id in re.split(r"[;,]", raw)
            if parent_id.strip()
        ]

    return []


def signature_html(
    author_name: str,
    author_email: str,
    leaders_by_email: Dict[str, Dict[str, Any]],
) -> str:

    leader = leaders_by_email.get(normalize_email(author_email))

    job_title = leader.get("job_title") if leader else "Secondary Teacher"

    safe_name = html.escape(author_name or "")
    safe_email = html.escape(author_email or "")
    safe_job_title = html.escape(job_title or "Secondary Teacher")

    return f"""
<div style="margin-top:18px; font-family:Tahoma, Arial, sans-serif; color:#000;">
  <p style="margin:0;"><b><span style="font-family:Tahoma, Arial, sans-serif; color:black;">{safe_name}</span></b></p>
  <p style="margin:0;"><span style="font-size:9pt; font-family:Tahoma, Arial, sans-serif; color:black;">{safe_job_title}</span></p>
  <p style="margin:0;"><b><span style="font-size:8pt; font-family:Tahoma, Arial, sans-serif; color:black;">Yew Chung International School of Shanghai&nbsp;(Pudong)</span></b></p>
  <p style="margin:0;"><span style="font-size:8pt; font-family:Tahoma, Arial, sans-serif; color:black;">Century Park Campus, 1433 Dongxiu Road, Shanghai 200127, China</span></p>
  <p style="margin:0; background:white;">
    <b><span style="font-size:8pt; font-family:Tahoma, Arial, sans-serif; color:black;">T</span></b><span style="font-size:8pt; font-family:Tahoma, Arial, sans-serif; color:black;">:&nbsp;</span>
    <u><span style="font-size:8pt; font-family:Tahoma, Arial, sans-serif; color:#005391;">+86 021 2226 7666</span></u>
    <span style="font-size:8pt; font-family:Tahoma, Arial, sans-serif; color:black;">&nbsp;|&nbsp;&nbsp;<b>E</b>:&nbsp;</span>
    <a href="mailto:{safe_email}" style="font-size:8pt; font-family:Tahoma, Arial, sans-serif; color:#0563C1;">{safe_email}</a>
    <span style="font-size:8pt; font-family:Tahoma, Arial, sans-serif; color:black;">&nbsp;|&nbsp;&nbsp;<b>W</b>:&nbsp;</span>
    <a href="http://www.ycis-sh.com/" style="font-size:8pt; font-family:Tahoma, Arial, sans-serif; color:#0563C1;">www.ycis-sh.com</a>
  </p>
  <div style="height:6px;"></div>
  <table border="0" cellspacing="0" cellpadding="0" style="border-collapse:collapse;">
    <tr>
      <td width="63" style="width:47.2pt; border:none; border-right:solid #000 1px; padding:0 7px 0 7px;">
        <img border="0" width="37" height="52" style="width:37px; height:52px;" src="https://osswebsite.ycyw.com/ycis-sh/vr-tour/gubei/en/assets/bd3jk5tkOa4/2/cad6490096cf56303af3d601737e7544v5.png" alt="YCIS logo">
      </td>
      <td width="417" style="width:312.9pt; padding:0;">
        <span style="font-family:Tahoma, Arial, sans-serif;">&nbsp;&nbsp;&nbsp;</span>
        <img border="0" width="181" height="51" style="width:181px; height:51px;" src="https://www.ycis-sh.com/images/ourstory/YCYW-90th-PLogo-TaglineENTC-VerticalEN-RGB-Colour-Sep2021.png" alt="YCYW 90th anniversary logo">
        <span style="font-family:Tahoma, Arial, sans-serif;">&nbsp;&nbsp;</span>
        <img border="0" width="51" height="51" style="width:51px; height:51px;" src="https://www.ycis-sh.com/images/dummyimage/ycis-sh-wechat-qrcode.jpg" alt="YCIS WeChat QR code">
      </td>
    </tr>
  </table>
  <p style="margin:0;">
    <a href="https://www.ycyw-edu.com/" style="font-size:8pt; font-family:Tahoma, Arial, sans-serif; color:#044A91;"><b>YCYW Education Network</b></a>
  </p>
</div>
""".strip()


def build_email_html(
    cleaned_note_html: str,
    attachments: List[Dict[str, str]],
    author_name: str,
    author_email: str,
    leaders_by_email: Dict[str, Dict[str, Any]],
) -> str:

    return f"""
<div style="font-family:Arial, sans-serif; font-size:14px; color:#222; line-height:1.45;">
  <div>
    {cleaned_note_html}
  </div>

  {build_attachments_html(attachments)}

  {signature_html(author_name, author_email, leaders_by_email)}
</div>
""".strip()


def enrich_parent_notifications(
    raw_notes: List[Dict[str, Any]],
    student_index: Dict[str, Dict[str, Any]],
    parent_index: Dict[str, Dict[str, Any]],
    teacher_index: Dict[str, Dict[str, Any]],
    leaders_by_email: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:

    notifications = []

    for note in raw_notes:
        next_step = note.get("next_step", "").strip().lower()

        if next_step != TARGET_NEXT_STEP:
            continue

        author_id = str(note.get("author_id", "")).strip()
        author = teacher_index.get(author_id)
        author_email = teacher_email(author)

        if not author_email:
            continue

        if author_email not in leaders_by_email:
            continue

        student_id = str(note.get("student_id", "")).strip()
        student = student_index.get(student_id)

        if not student:
            continue

        parent_ids = student_parent_ids(student)

        if not parent_ids:
            continue

        raw_html = note.get("notes") or ""
        attachments = extract_attachments(raw_html)
        cleaned_html = clean_note_html(raw_html)

        author_name = note.get("reported_by", "").strip() or teacher_name(author)

        student_name = (
            f"{note.get('first_name', '').strip()} "
            f"{note.get('last_name', '').strip()}"
        ).strip()

        parent_recipients = []

        for parent_id in parent_ids:
            parent = parent_index.get(parent_id)

            if not parent:
                continue

            email_address = parent_email(parent)

            if not email_address:
                continue

            parent_recipients.append({
                "parent_id": parent_id,
                "parent_name": parent_name(parent),
                "parent_email": email_address,
            })

        if not parent_recipients:
            continue

        notifications.append({
            "behaviour_note_id": str(note.get("id", "")).strip(),
            "notification_type": "parent_behaviour_message",
            "student_id": student_id,
            "student_name": student_name,
            "student_email": normalize_email(note.get("email")),
            "grade": note.get("grade", "").strip(),
            "next_step": note.get("next_step", "").strip(),
            "reported_by": author_name,
            "reported_by_email": author_email,
            "reply_to": author_email,
            "incident_time": note.get("incident_time"),
            "created_at": note.get("created_at"),
            "updated_at": note.get("updated_at"),
            "visible_to_parents": bool(note.get("visible_to_parents")),
            "visible_to_students": bool(note.get("visible_to_students")),
            "attachments": attachments,
            "parent_recipients": parent_recipients,
            "to": ";".join([
                parent["parent_email"]
                for parent in parent_recipients
            ]),
            "subject": "Student Update from YCIS Shanghai Pudong",
            "body_html": build_email_html(
                cleaned_html,
                attachments,
                author_name,
                author_email,
                leaders_by_email,
            ),
        })

    log(f"Prepared {len(notifications)} parent notification candidates")
    return notifications


def main() -> None:
    sent_note_ids = load_sent_note_ids(PARENT_MESSAGE_LOG_PATH)

    access_token = get_access_token()
    modified_since = get_modified_since()

    log(f"Using modified_since={modified_since}")

    behavior_notes = get_paginated(
        access_token,
        "/behavior/notes",
        "behavior_notes",
        {"modified_since": modified_since},
    )

    relevant_unsent_notes = []

    for note in behavior_notes:
        note_id = str(note.get("id", "")).strip()

        if not note_id:
            continue

        if note_id in sent_note_ids:
            continue

        if note.get("next_step", "").strip().lower() != TARGET_NEXT_STEP:
            continue

        relevant_unsent_notes.append(note)

    log(f"Relevant unsent parent behaviour notes found: {len(relevant_unsent_notes)}")

    if not relevant_unsent_notes:
        log("No relevant unsent parent behaviour notes found. Terminating before heavy API calls.")
        return

    students = get_paginated(access_token, "/students", "students")
    parents = get_paginated(access_token, "/parents", "parents")
    teachers = get_paginated(access_token, "/teachers", "teachers")

    leaders_by_email = load_leader_contacts()

    parent_notifications = enrich_parent_notifications(
        relevant_unsent_notes,
        build_student_index(students),
        build_parent_index(parents),
        build_teacher_index(teachers),
        leaders_by_email,
    )

    if not parent_notifications:
        log("No parent notifications after enrichment. Skipping Power Automate call.")
        return

    payload = {
        "run_timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "academic_year": MB_ACADEMIC_YEAR_NAME,
        "modified_since": modified_since,
        "message_log_path": PARENT_MESSAGE_LOG_PATH,
        "counts": {
            "sent_note_ids_loaded": len(sent_note_ids),
            "relevant_unsent_notes": len(relevant_unsent_notes),
            "parent_notifications": len(parent_notifications),
        },
        "parent_notifications": parent_notifications,
    }

    log(f"Posting payload to Power Automate ({len(parent_notifications)} parent notifications)")

    response = requests.post(
        PA_BEHAVIOUR_PARENT_NOTIFICATION_FLOW_URL,
        json=payload,
        timeout=REQUEST_TIMEOUT,
    )

    response.raise_for_status()

    log("Power Automate callback completed successfully")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        log(f"ERROR: {exc}")
        sys.exit(1)

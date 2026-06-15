import csv
import html
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import requests
from bs4 import BeautifulSoup


MB_TOKEN_URL = os.environ["MB_TOKEN_URL"]
MB_BASE_URL = os.environ["MB_BASE_URL"].rstrip("/")
MB_SCHOOL_URL = os.environ["MB_SCHOOL_URL"].rstrip("/")
MB_CLIENT_ID = os.environ["MB_CLIENT_ID"]
MB_CLIENT_SECRET = os.environ["MB_CLIENT_SECRET"]
PA_MERIT_NOTIFICATION_FLOW_URL = os.environ["PA_MERIT_NOTIFICATION_FLOW_URL"]
MB_ACADEMIC_YEAR_NAME = os.environ.get("MB_ACADEMIC_YEAR_NAME", "").strip()

LEADER_CONTACTS_CSV = os.environ.get("LEADER_CONTACTS_CSV", "config/leader_contacts.csv")

SECONDARY_GRADES = {"7", "8", "9", "10", "11", "12", "13"}
POSITIVE_BEHAVIOUR_TYPES = {"Positive - Academic", "Positive - Behaviour"}
REQUEST_TIMEOUT = 45
PER_PAGE = 500
SHANGHAI_TZ = timezone(timedelta(hours=8))


def log(message: str) -> None:
    print(f"[daily-merit-notifications] {message}", flush=True)


def get_nested_value(obj: Dict[str, Any], *keys: str) -> Any:
    if not obj:
        return None
    for key in keys:
        if key in obj and obj[key] not in (None, ""):
            return obj[key]
    return None


def normalize_email(value: Optional[str]) -> str:
    return (value or "").strip().lower()


def normalize_grade(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"^Year\s+", "", str(value).strip(), flags=re.IGNORECASE).strip()


def merit_type_from_behavior_type(behavior_type: str) -> str:
    if behavior_type == "Positive - Academic":
        return "Academics"
    if behavior_type == "Positive - Behaviour":
        return "Behaviour"
    return behavior_type


def display_student_name(note: Dict[str, Any], student: Optional[Dict[str, Any]] = None) -> str:
    first = (
        get_nested_value(note, "first_name")
        or get_nested_value(student or {}, "first_name")
        or ""
    ).strip()

    preferred = (
        get_nested_value(note, "preferred_name")
        or get_nested_value(student or {}, "preferred_name", "nickname")
        or ""
    ).strip()

    last = (
        get_nested_value(note, "last_name")
        or get_nested_value(student or {}, "last_name")
        or ""
    ).strip()

    if preferred and preferred.lower() != first.lower():
        given = f"{first} ({preferred})"
    else:
        given = first or preferred

    full_name = f"{given} {last}".strip()
    return full_name or str(note.get("student_id", "Unknown student"))


def parse_datetime(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except Exception:
        return None


def notification_window_shanghai() -> tuple:
    today_shanghai = datetime.now(SHANGHAI_TZ).date()

    if today_shanghai.weekday() == 0:  # Monday
        start_date = today_shanghai - timedelta(days=3)  # Friday
    else:
        start_date = today_shanghai - timedelta(days=1)  # yesterday

    end_date = today_shanghai - timedelta(days=1)
    return start_date, end_date


def is_in_notification_window_shanghai(value: Optional[str]) -> bool:
    dt = parse_datetime(value)
    if not dt:
        return False

    start_date, end_date = notification_window_shanghai()
    note_date_shanghai = dt.astimezone(SHANGHAI_TZ).date()

    return start_date <= note_date_shanghai <= end_date


def notification_window_label() -> str:
    start_date, end_date = notification_window_shanghai()
    if start_date == end_date:
        return str(start_date)
    return f"{start_date} to {end_date}"


def format_date(value: Optional[str]) -> str:
    dt = parse_datetime(value)
    return dt.strftime("%d %b %Y") if dt else (value or "")


def get_modified_since() -> str:
    now_shanghai = datetime.now(SHANGHAI_TZ)

    if now_shanghai.weekday() == 0:  # Monday
        hours_back = 96
    else:
        hours_back = 48

    return (datetime.now(timezone.utc) - timedelta(hours=hours_back)).isoformat()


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
    return {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}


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
    return re.sub(r"\s*\d+(?:\.\d+)?\s*(KB|MB|GB)\s*$", "", name, flags=re.IGNORECASE).strip()


def clean_note_html(raw_html: str) -> str:
    soup = BeautifulSoup(raw_html or "", "html.parser")

    for tag in soup.find_all(["a", "img"]):
        if tag.has_attr("href"):
            tag["href"] = absolute_mb_url(tag["href"])
        if tag.has_attr("src"):
            tag["src"] = absolute_mb_url(tag["src"])

    for link in soup.find_all("a"):
        data_name = link.get("data-name")
        if data_name:
            link.string = clean_attachment_name(data_name)

        for size_span in link.select(".fr-file-size"):
            size_span.decompose()

        text = link.get_text(" ", strip=True)
        if text:
            link.string = clean_attachment_name(text)

    return str(soup)


def note_to_plain_text(raw_html: str) -> str:
    soup = BeautifulSoup(raw_html or "", "html.parser")
    for tag in soup.find_all(["a", "img"]):
        tag.decompose()
    text = html.unescape(soup.get_text(" ", strip=True))
    return re.sub(r"\s+", " ", text).strip()


def extract_attachments(raw_html: str) -> List[Dict[str, str]]:
    soup = BeautifulSoup(raw_html or "", "html.parser")
    attachments = []

    for link in soup.find_all("a"):
        href = link.get("href")
        if href and "/attachments" in href:
            raw_name = link.get("data-name") or link.get_text(" ", strip=True) or "Attachment"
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


def load_leader_contacts() -> List[Dict[str, Any]]:
    leaders = []

    with open(LEADER_CONTACTS_CSV, newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)

        for row in reader:
            if MB_ACADEMIC_YEAR_NAME and row.get("academic_year", "").strip() != MB_ACADEMIC_YEAR_NAME:
                continue

            year_levels = {
                normalize_grade(part)
                for part in (row.get("year_levels") or "").split(";")
                if normalize_grade(part)
            }

            leaders.append({
                "name": row.get("name", "").strip(),
                "email": normalize_email(row.get("email")),
                "academic_year": row.get("academic_year", "").strip(),
                "year_levels": year_levels,
                "job_title": row.get("job_title", "").strip(),
            })

    log(f"Loaded {len(leaders)} leader contacts")
    return leaders


def leader_by_email(leaders: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {leader["email"]: leader for leader in leaders if leader.get("email")}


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
    full = f"{teacher.get('first_name', '')} {teacher.get('last_name', '')}".strip()
    return full or teacher.get("name", "") or teacher.get("full_name", "")


def student_parent_ids(student: Dict[str, Any]) -> List[str]:
    raw = student.get("parent_ids") or student.get("parents_ids") or student.get("guardian_ids") or []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str):
        return [x.strip() for x in re.split(r"[;,]", raw) if x.strip()]
    return []


def student_homeroom_advisor_ids(student: Dict[str, Any]) -> List[str]:
    advisor_ids = []

    primary = student.get("homeroom_advisor_id")
    if primary not in (None, ""):
        advisor_ids.append(str(primary).strip())

    additional = student.get("additional_homeroom_advisor_ids") or []

    if isinstance(additional, list):
        advisor_ids.extend(str(x).strip() for x in additional if str(x).strip())
    elif isinstance(additional, str):
        advisor_ids.extend(x.strip() for x in re.split(r"[;,]", additional) if x.strip())

    return list(dict.fromkeys(advisor_ids))


def parent_email(parent: Dict[str, Any]) -> str:
    return normalize_email(parent.get("email"))


def parent_name(parent: Dict[str, Any]) -> str:
    full = f"{parent.get('first_name', '')} {parent.get('last_name', '')}".strip()
    return full or parent.get("name", "") or parent.get("full_name", "")


def badge_html() -> str:
    return """
<div style="text-align:center; margin: 18px 0;">
  <div style="display:inline-block; background:#fff8dc; border:2px solid #f2c94c; border-radius:18px; padding:14px 22px; font-family:Arial, sans-serif; color:#5a3b00; box-shadow:0 2px 6px rgba(0,0,0,0.12);">
    <div style="font-size:24px; line-height:1; margin-bottom:6px;">★ ✨ ★</div>
    <div style="font-size:18px; font-weight:bold;">Secondary Merit Award</div>
    <div style="font-size:13px; margin-top:4px;">Celebrating positive contributions to our school community</div>
  </div>
</div>
""".strip()


def signature_html(author_name: str, author_email: str, leaders_by_email: Dict[str, Dict[str, Any]]) -> str:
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


def teams_signature_html(author_name: str, author_email: str, leaders_by_email: Dict[str, Dict[str, Any]]) -> str:
    leader = leaders_by_email.get(normalize_email(author_email))
    job_title = leader.get("job_title") if leader else "Secondary Teacher"

    return f"""
<div style="margin-top:20px; padding-top:12px; border-top:1px solid #ddd; color:#444;">
  <strong>{html.escape(author_name)}</strong><br>
  {html.escape(job_title)}<br>
  YCIS Shanghai Pudong
</div>
""".strip()


def build_parent_email_html(note, student_name, author_name, author_email, leaders_by_email, parent_greeting_name):
    return f"""
<div style="font-family:Arial, sans-serif; font-size:14px; color:#222; line-height:1.45;">
  {badge_html()}
  <p>Dear {html.escape(parent_greeting_name)},</p>
  <p>I am writing to let you know that {html.escape(student_name)} has received a merit for {html.escape(note["merit_type_lower"])}.</p>
  <div>{note["note_html"]}</div>
  <p>I hope that you will be pleased to hear this, and that you will take a moment to celebrate this positive contribution to life at YCIS Shanghai Pudong. This merit will be recorded on your child’s academic record.</p>
  {signature_html(author_name, author_email, leaders_by_email)}
</div>
""".strip()


def build_student_message_html(note, student_name, author_name, author_email, leaders_by_email):
    return f"""
<div style="font-family:Arial, sans-serif; font-size:14px; color:#222; line-height:1.5;">
  <div style="text-align:center; margin-bottom:18px;">
    <div style="font-size:26px;">★ ✨ ★</div>
    <div style="font-size:22px; font-weight:bold; color:#1f1f1f;">Secondary Merit Award</div>
    <div style="color:#666; margin-top:4px;">Celebrating positive contributions to our school community</div>
  </div>

  <p>Hi {html.escape(student_name)},</p>

  <p>
    Congratulations, you have received a merit for
    <strong>{html.escape(note["merit_type_lower"])}</strong>.
  </p>

  <div>{note["note_html"]}</div>

  {teams_signature_html(author_name, author_email, leaders_by_email)}
</div>
""".strip()


def build_summary_cards(notes):
    cards = []

    for i, note in enumerate(notes):
        background = "#ffffff" if i % 2 == 0 else "#f4f7fb"

        cards.append(f"""
<div style="border:1px solid #d9e2ec; border-radius:12px; padding:14px; margin:12px 0; background:{background}; font-family:Arial, sans-serif;">
  <p style="margin:0 0 8px 0; line-height:1.5;">
    <strong style="color:#1f77a8;">{html.escape(note["student_display"])}</strong><br>
    Year {html.escape(note["grade"])} • {html.escape(note["merit_type"])}<br>
    <span style="color:#666;">Awarded by {html.escape(note["reported_by"])}</span>
  </p>
  <div style="margin-top:10px; padding-top:10px; border-top:1px solid #d9e2ec; color:#222; line-height:1.5;">
    {html.escape(note["note_plain"])}
  </div>
</div>
""")

    return "".join(cards)


def build_batch_summary_html(title, intro, notes):
    return f"""
<div style="font-family:Arial, sans-serif; font-size:14px; color:#222; line-height:1.45;">
  <h2 style="margin-bottom:8px;">{html.escape(title)}</h2>
  <p>{html.escape(intro)}</p>
  {build_summary_cards(notes)}
</div>
""".strip()


def enrich_notes(raw_notes, student_index, teacher_index):
    enriched = []

    for note in raw_notes:
        behavior_type = note.get("behavior_type", "").strip()
        if behavior_type not in POSITIVE_BEHAVIOUR_TYPES:
            continue

        grade = normalize_grade(note.get("grade"))
        if grade not in SECONDARY_GRADES:
            continue

        note_date_source = note.get("incident_time") or note.get("created_at")
        if not is_in_notification_window_shanghai(note_date_source):
            continue

        student_id = str(note.get("student_id", "")).strip()
        student = student_index.get(student_id, {})

        author_id = str(note.get("author_id", "")).strip()
        author = teacher_index.get(author_id, {})

        raw_html = note.get("notes") or ""
        merit_type = merit_type_from_behavior_type(behavior_type)

        enriched.append({
            "id": note.get("id"),
            "student_id": student_id,
            "student_display": display_student_name(note, student),
            "student_email": normalize_email(note.get("email") or student.get("email")),
            "grade": grade,
            "behavior_type": behavior_type,
            "merit_type": merit_type,
            "merit_type_lower": merit_type.lower(),
            "reported_by": note.get("reported_by", "").strip() or teacher_name(author),
            "author_id": author_id,
            "author_email": teacher_email(author),
            "date_display": format_date(note_date_source),
            "incident_time": note.get("incident_time"),
            "created_at": note.get("created_at"),
            "note_html": clean_note_html(raw_html),
            "note_plain": note_to_plain_text(raw_html),
            "attachments": extract_attachments(raw_html),
            "visible_to_parents": bool(note.get("visible_to_parents")),
            "visible_to_students": bool(note.get("visible_to_students")),
            "student": student,
        })

    enriched.sort(key=lambda x: (int(x["grade"]), x["student_display"]))
    log(f"Filtered to {len(enriched)} positive secondary notes from notification window {notification_window_label()}")
    return enriched


def build_leader_emails(notes, leaders):
    emails = []
    for leader in leaders:
        leader_years = leader.get("year_levels", set())
        relevant_notes = [note for note in notes if note["grade"] in leader_years]
        if not relevant_notes:
            continue

        emails.append({
            "to": leader["email"],
            "to_name": leader["name"],
            "subject": "Secondary Merits at a Glance",
            "body_html": build_batch_summary_html(
                "Secondary Merits at a Glance",
                "Below are the recent positive highlights and key achievements for your relevant year levels.",
                relevant_notes,
            ),
            "email_type": "leader_summary",
            "year_levels": sorted(leader_years),
        })
    return emails


def build_advisor_emails(notes, teacher_index):
    notes_by_advisor_email = defaultdict(list)
    advisor_names = {}

    for note in notes:
        for advisor_id in student_homeroom_advisor_ids(note.get("student") or {}):
            advisor = teacher_index.get(advisor_id)
            email_address = teacher_email(advisor)
            if not email_address:
                continue
            notes_by_advisor_email[email_address].append(note)
            advisor_names[email_address] = teacher_name(advisor)

    emails = []
    for advisor_email, advisor_notes in notes_by_advisor_email.items():
        emails.append({
            "to": advisor_email,
            "to_name": advisor_names.get(advisor_email, ""),
            "subject": "Homeroom Merit Summary",
            "body_html": build_batch_summary_html(
                "Homeroom Merit Summary",
                "Below are the recent positive merits for students in your homeroom.",
                advisor_notes,
            ),
            "email_type": "homeroom_advisor_summary",
        })
    return emails


def build_parent_emails(notes, parent_index, leaders_by_email):
    emails = []

    for note in notes:
        parent_ids = student_parent_ids(note.get("student") or {})

        for parent_id in parent_ids:
            parent = parent_index.get(parent_id)
            if not parent:
                continue

            email_address = parent_email(parent)
            if not email_address:
                continue

            this_parent_name = parent_name(parent) or "Parents"

            emails.append({
                "to": email_address,
                "to_name": this_parent_name,
                "reply_to": note["author_email"],
                "subject": f"Merit Awarded to {note['student_display']}",
                "body_html": build_parent_email_html(
                    note,
                    note["student_display"],
                    note["reported_by"],
                    note["author_email"],
                    leaders_by_email,
                    this_parent_name,
                ),
                "email_type": "parent_merit",
                "student_id": note["student_id"],
                "student_name": note["student_display"],
                "note_id": note["id"],
                "merit_type": note["merit_type"],
            })

    return emails


def build_student_messages(notes, leaders_by_email):
    messages = []

    for note in notes:
        if not note["student_email"]:
            continue

        messages.append({
            "student_email": note["student_email"],
            "fallback_email": note["student_email"],
            "reply_to": note["author_email"],
            "subject": f"Merit Awarded: {note['merit_type']}",
            "body_html": build_student_message_html(
                note,
                note["student_display"],
                note["reported_by"],
                note["author_email"],
                leaders_by_email,
            ),
            "message_type": "student_teams_merit",
            "student_id": note["student_id"],
            "student_name": note["student_display"],
            "note_id": note["id"],
            "merit_type": note["merit_type"],
        })

    return messages


def main() -> None:
    access_token = get_access_token()
    modified_since = get_modified_since()
    start_date, end_date = notification_window_shanghai()

    log(f"Using modified_since={modified_since}")
    log(f"Filtering merits to notification window in Shanghai time: {notification_window_label()}")

    behavior_notes = get_paginated(access_token, "/behavior/notes", "behavior_notes", {"modified_since": modified_since})
    students = get_paginated(access_token, "/students", "students")
    parents = get_paginated(access_token, "/parents", "parents")
    teachers = get_paginated(access_token, "/teachers", "teachers")

    leaders = load_leader_contacts()
    leaders_by_email = leader_by_email(leaders)

    teacher_index = build_teacher_index(teachers)

    notes = enrich_notes(
        behavior_notes,
        build_student_index(students),
        teacher_index,
    )

    payload = {
        "run_timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "academic_year": MB_ACADEMIC_YEAR_NAME,
        "modified_since": modified_since,
        "filter_date_timezone": "Asia/Shanghai",
        "filter_date_start": str(start_date),
        "filter_date_end": str(end_date),
        "filter_date": notification_window_label(),
        "counts": {"positive_secondary_notes": len(notes)},
        "leader_emails": build_leader_emails(notes, leaders),
        "homeroom_advisor_emails": build_advisor_emails(notes, teacher_index),
        "parent_emails": build_parent_emails(notes, build_parent_index(parents), leaders_by_email),
        "student_teams_messages": build_student_messages(notes, leaders_by_email),
    }

    payload["counts"].update({
        "leader_emails": len(payload["leader_emails"]),
        "homeroom_advisor_emails": len(payload["homeroom_advisor_emails"]),
        "parent_emails": len(payload["parent_emails"]),
        "student_teams_messages": len(payload["student_teams_messages"]),
    })

    log(f"Posting payload to Power Automate: {payload['counts']}")

    response = requests.post(
        PA_MERIT_NOTIFICATION_FLOW_URL,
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

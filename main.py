"""AI Meeting-Scheduling Agent — LIVE (real Google APIs + free Gemini LLM).

Connects to real Gmail + Google Calendar via OAuth 2.0 and uses the FREE Google
Gemini API for free-text meeting extraction (no paid Anthropic key needed).

Workflow per email (last 48h):
  1. cheap keyword pre-filter (rules layer)
  2. Gemini extraction (intent + fields, structured JSON output)
  3. validate mandatory Date & Time (fail gracefully if missing)
  4. check Google Calendar availability (FreeBusy)
  5. free -> create event ; busy -> reply "לא ניתן לקיים את הפגישה"
  6. mark processed (unless --dry-run)

Auth: drops `credentials.json` (OAuth client) in; first run opens a browser and
writes `token.json`, which is refreshed automatically thereafter.

Run:
    uv run --extra live main.py --dry-run     # read + classify, no writes
    uv run --extra live main.py               # act for real
    uv run --extra live main.py --hours 24 -v

API key: set GEMINI_API_KEY (or GOOGLE_API_KEY) in .env — free from
https://aistudio.google.com/apikey (no credit card required).
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage as MimeMessage
from email.utils import parseaddr
from enum import Enum
from pathlib import Path
from typing import List, Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from google import genai
from google.genai import types
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from pydantic import BaseModel, Field

logger = logging.getLogger("meeting_agent")

# Load .env from the project root if present (no error if missing).
load_dotenv()


# =========================================================================== #
# 1. CONFIG
# =========================================================================== #
PROJECT_ROOT = Path(__file__).resolve().parent

# OAuth scopes: read+mark mail, send replies, read/write calendar.
SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/calendar",
]

# The exact rejection text mandated by the spec.
REJECTION_MESSAGE = "לא ניתן לקיים את הפגישה"


def _path(env_name: str, default: str) -> Path:
    p = Path(os.getenv(env_name, default))
    return p if p.is_absolute() else (PROJECT_ROOT / p)


def _int(env_name: str, default: int) -> int:
    try:
        return int(os.getenv(env_name, str(default)))
    except ValueError:
        return default


def _float(env_name: str, default: float) -> float:
    try:
        return float(os.getenv(env_name, str(default)))
    except ValueError:
        return default


def _gemini_key() -> str:
    """Accept GEMINI_API_KEY first, then GOOGLE_API_KEY (both work with the SDK)."""
    return os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or ""


@dataclass(frozen=True)
class Settings:
    """Immutable runtime settings, all env-driven."""

    gemini_api_key: str = field(default_factory=_gemini_key)
    model: str = field(default_factory=lambda: os.getenv("GEMINI_MODEL", "gemini-2.5-flash"))

    credentials_file: Path = field(
        default_factory=lambda: _path("MEETING_AGENT_CREDENTIALS_FILE", "credentials.json")
    )
    token_file: Path = field(default_factory=lambda: _path("MEETING_AGENT_TOKEN_FILE", "token.json"))

    lookback_hours: int = field(default_factory=lambda: _int("MEETING_AGENT_LOOKBACK_HOURS", 48))
    default_duration_min: int = field(
        default_factory=lambda: _int("MEETING_AGENT_DEFAULT_DURATION_MIN", 60)
    )
    timezone: str = field(default_factory=lambda: os.getenv("MEETING_AGENT_TIMEZONE", "Asia/Jerusalem"))
    min_confidence: float = field(default_factory=lambda: _float("MEETING_AGENT_MIN_CONFIDENCE", 0.6))
    calendar_id: str = field(default_factory=lambda: os.getenv("MEETING_AGENT_CALENDAR_ID", "primary"))
    max_emails: int = field(default_factory=lambda: _int("MEETING_AGENT_MAX_EMAILS", 25))

    def validate(self) -> None:
        if not self.gemini_api_key:
            raise RuntimeError(
                "No Gemini key found. Set GEMINI_API_KEY (or GOOGLE_API_KEY) in .env.\n"
                "Get one free at https://aistudio.google.com/apikey (no credit card)."
            )
        if not self.credentials_file.exists():
            raise RuntimeError(
                f"OAuth client file not found: {self.credentials_file}\n"
                "Create an OAuth client (Desktop app) in Google Cloud Console, enable the "
                "Gmail + Calendar APIs, and download it as credentials.json."
            )


settings = Settings()


# =========================================================================== #
# 2. MODELS
# =========================================================================== #
class MeetingExtraction(BaseModel):
    """Structured object Gemini must return for one email.

    Field descriptions are sent to the model as the schema; relative dates are
    resolved against the "Current date/time" given in the prompt, and missing
    date/time MUST be returned as null (never invented).
    """

    is_meeting_invitation: bool = Field(
        description="True only if this email is a free-text request to schedule a meeting."
    )
    date: Optional[str] = Field(
        default=None, description="Meeting date in strict ISO YYYY-MM-DD, or null if not stated."
    )
    time: Optional[str] = Field(
        default=None, description="Start time in 24h HH:MM, or null if not stated."
    )
    participants: List[str] = Field(
        default_factory=list, description="Names and/or email addresses of attendees mentioned."
    )
    location: Optional[str] = Field(
        default=None, description="Physical place or video link, or null if not stated."
    )
    duration_minutes: Optional[int] = Field(
        default=None, description="Explicit meeting length in minutes if stated, else null."
    )
    confidence: float = Field(
        default=0.0, description="Confidence 0-1 that this is a genuine meeting request."
    )
    reasoning: str = Field(default="", description="One short sentence explaining the classification.")


@dataclass
class EmailMessage:
    """Normalized Gmail message."""

    id: str
    thread_id: str
    sender: str
    sender_email: str
    subject: str
    body: str
    message_id_header: str


class ProcessStatus(str, Enum):
    SCHEDULED = "SCHEDULED"
    REJECTED = "REJECTED"
    NOT_A_MEETING = "NOT_A_MEETING"
    INVALID = "INVALID"
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    ERROR = "ERROR"


@dataclass
class ProcessResult:
    email_id: str
    sender: str
    subject: str
    status: ProcessStatus
    detail: str = ""

    def __str__(self) -> str:
        return f"[{self.status.value:<14}] {self.subject[:48]!r} <- {self.sender} :: {self.detail}"


# =========================================================================== #
# 3. OAUTH
# =========================================================================== #
def get_credentials() -> Credentials:
    """Return valid OAuth credentials, refreshing or creating them as needed."""
    creds: Optional[Credentials] = None

    if settings.token_file.exists():
        try:
            creds = Credentials.from_authorized_user_file(str(settings.token_file), SCOPES)
        except Exception as exc:
            logger.warning("Could not read %s (%s); re-authenticating.", settings.token_file, exc)
            creds = None

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                logger.info("Access token expired; refreshing.")
                creds.refresh(Request())
            except Exception as exc:
                logger.warning("Token refresh failed (%s); starting a new consent flow.", exc)
                creds = None

        if not creds or not creds.valid:
            settings.validate()
            logger.info("Launching local OAuth consent flow (a browser window will open).")
            flow = InstalledAppFlow.from_client_secrets_file(str(settings.credentials_file), SCOPES)
            creds = flow.run_local_server(port=0)

        settings.token_file.write_text(creds.to_json(), encoding="utf-8")
        logger.info("Saved credentials to %s", settings.token_file)

    return creds


# =========================================================================== #
# 4. GMAIL CLIENT
# =========================================================================== #
class GmailClient:
    def __init__(self, credentials):
        self.service = build("gmail", "v1", credentials=credentials, cache_discovery=False)

    def list_recent_messages(self, hours: Optional[int] = None, max_results: Optional[int] = None) -> List[str]:
        """Message IDs from the last ``hours`` via a precise ``after:<epoch>`` query."""
        hours = hours if hours is not None else settings.lookback_hours
        max_results = max_results if max_results is not None else settings.max_emails
        after_epoch = int((datetime.now(timezone.utc) - timedelta(hours=hours)).timestamp())
        query = f"in:inbox after:{after_epoch}"

        try:
            ids: List[str] = []
            page_token = None
            while True:
                resp = (
                    self.service.users().messages()
                    .list(userId="me", q=query, maxResults=min(100, max_results), pageToken=page_token)
                    .execute()
                )
                ids.extend(m["id"] for m in resp.get("messages", []))
                page_token = resp.get("nextPageToken")
                if not page_token or len(ids) >= max_results:
                    break
            return ids[:max_results]
        except HttpError as exc:
            logger.error("Gmail list failed: %s", exc)
            return []

    def get_message(self, message_id: str) -> EmailMessage:
        msg = self.service.users().messages().get(userId="me", id=message_id, format="full").execute()
        payload = msg.get("payload", {})
        headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
        sender = headers.get("from", "")
        _, sender_email = parseaddr(sender)
        return EmailMessage(
            id=message_id,
            thread_id=msg.get("threadId", ""),
            sender=sender,
            sender_email=sender_email,
            subject=headers.get("subject", "(no subject)"),
            body=self._extract_plaintext(payload),
            message_id_header=headers.get("message-id", ""),
        )

    @staticmethod
    def _extract_plaintext(payload: dict) -> str:
        """Walk the MIME tree; prefer text/plain, fall back to lightly-stripped HTML."""

        def decode(data: str) -> str:
            return base64.urlsafe_b64decode(data.encode("utf-8")).decode("utf-8", errors="replace")

        def walk(part: dict) -> tuple[str, str]:
            mime = part.get("mimeType", "")
            data = part.get("body", {}).get("data")
            plain, html = "", ""
            if data:
                if mime == "text/plain":
                    plain = decode(data)
                elif mime == "text/html":
                    html = decode(data)
            for sub in part.get("parts", []) or []:
                p, h = walk(sub)
                plain = plain or p
                html = html or h
            return plain, html

        plain, html = walk(payload)
        if plain.strip():
            return plain.strip()
        if html.strip():
            text = re.sub(r"<[^>]+>", " ", html)
            return re.sub(r"\s+", " ", text).strip()
        return ""

    def send_reply(self, email: EmailMessage, body_text: str) -> None:
        mime = MimeMessage()
        mime["To"] = email.sender_email
        mime["Subject"] = self._reply_subject(email.subject)
        if email.message_id_header:
            mime["In-Reply-To"] = email.message_id_header
            mime["References"] = email.message_id_header
        mime.set_content(body_text)
        raw = base64.urlsafe_b64encode(mime.as_bytes()).decode("utf-8")
        self.service.users().messages().send(
            userId="me", body={"raw": raw, "threadId": email.thread_id}
        ).execute()
        logger.info("Sent reply to %s", email.sender_email)

    def mark_as_read(self, message_id: str) -> None:
        try:
            self.service.users().messages().modify(
                userId="me", id=message_id, body={"removeLabelIds": ["UNREAD"]}
            ).execute()
        except HttpError as exc:
            logger.warning("Could not mark %s read: %s", message_id, exc)

    @staticmethod
    def _reply_subject(subject: str) -> str:
        return subject if subject.lower().startswith("re:") else f"Re: {subject}"


# =========================================================================== #
# 5. CALENDAR CLIENT
# =========================================================================== #
class CalendarClient:
    def __init__(self, credentials):
        self.service = build("calendar", "v3", credentials=credentials, cache_discovery=False)
        self.tz = ZoneInfo(settings.timezone)
        self.calendar_id = settings.calendar_id

    def build_start(self, date_str: str, time_str: str) -> datetime:
        naive = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
        return naive.replace(tzinfo=self.tz)

    def is_free(self, start: datetime, duration_min: int) -> bool:
        end = start + timedelta(minutes=duration_min)
        body = {
            "timeMin": start.isoformat(),
            "timeMax": end.isoformat(),
            "timeZone": settings.timezone,
            "items": [{"id": self.calendar_id}],
        }
        result = self.service.freebusy().query(body=body).execute()
        busy_blocks = result["calendars"][self.calendar_id].get("busy", [])
        if busy_blocks:
            logger.info("Slot %s is busy (%d block(s)).", start.isoformat(), len(busy_blocks))
        return len(busy_blocks) == 0

    def create_event(self, start, duration_min, summary, description="",
                     location=None, attendees=None) -> str:
        end = start + timedelta(minutes=duration_min)
        event: dict = {
            "summary": summary,
            "description": description,
            "start": {"dateTime": start.isoformat(), "timeZone": settings.timezone},
            "end": {"dateTime": end.isoformat(), "timeZone": settings.timezone},
        }
        if location:
            event["location"] = location
        valid_attendees = [{"email": a} for a in (attendees or []) if "@" in a]
        if valid_attendees:
            event["attendees"] = valid_attendees
        created = (
            self.service.events()
            .insert(calendarId=self.calendar_id, body=event, sendUpdates="all")
            .execute()
        )
        link = created.get("htmlLink", "")
        logger.info("Created event: %s", link)
        return link


# =========================================================================== #
# 6. PREFILTER (rules layer)
# =========================================================================== #
_MEETING_TERMS = [
    "meet", "meeting", "schedule", "calendar", "appointment", "call", "sync",
    "catch up", "available", "availability", "let's meet", "book a", "set up a",
    "zoom", "google meet", "teams",
    "פגישה", "להיפגש", "ניפגש", "נפגש", "פנוי", "פנויה", "זמין", "זמינה",
    "לתאם", "תיאום", "מועד", "שיחה", "זום", "ביקור",
]
_TIME_TERMS = [
    "today", "tomorrow", "monday", "tuesday", "wednesday", "thursday", "friday",
    "sunday", "saturday", "next week", "am", "pm", "o'clock", "at ",
    "מחר", "היום", "מחרתיים", "ראשון", "שני", "שלישי", "רביעי", "חמישי",
    "שישי", "שבת", "בשעה", "בבוקר", "בערב", "בצהריים",
]
_CLOCK_REGEX = re.compile(r"\b(\d{1,2}:\d{2}|\d{1,2}\s?(am|pm))\b", re.IGNORECASE)


def meeting_likelihood(subject: str, body: str) -> float:
    text = f"{subject}\n{body}".lower()
    meeting_hits = sum(1 for t in _MEETING_TERMS if t in text)
    time_hits = sum(1 for t in _TIME_TERMS if t in text)
    has_clock = bool(_CLOCK_REGEX.search(text))
    score = min(meeting_hits, 3) * 0.20 + min(time_hits, 2) * 0.10 + (0.2 if has_clock else 0.0)
    return min(score, 1.0)


def looks_like_meeting(subject: str, body: str, threshold: float = 0.2) -> bool:
    return meeting_likelihood(subject, body) >= threshold


# =========================================================================== #
# 7. GEMINI EXTRACTOR (decision layer — FREE LLM)
# =========================================================================== #
_SYSTEM_PROMPT = """\
You analyze a single email and decide whether it is a FREE-TEXT meeting request
(someone proposing to meet, written in natural language — NOT a formal calendar
invitation).

Rules:
- is_meeting_invitation = true ONLY for genuine requests to schedule a meeting.
  Newsletters, receipts, notifications, marketing and general correspondence are false.
- date -> strict ISO YYYY-MM-DD ; time -> 24-hour HH:MM (start time).
- Resolve relative dates ("today", "tomorrow", "next Tuesday") against the
  "Current date/time" provided, using the given timezone.
- If the email does NOT clearly state a date, return date = null.
  If it does NOT clearly state a time, return time = null. NEVER invent them.
- participants = names and/or emails mentioned ; location = place or video link.
- The email may be in Hebrew or English. Handle both.
- confidence is 0-1 ; reasoning is one short sentence.
"""


class GeminiExtractor:
    """Free-text classification + extraction using the free Gemini API."""

    def __init__(self) -> None:
        self.client = genai.Client(api_key=settings.gemini_api_key)
        self.tz = ZoneInfo(settings.timezone)

    def extract(self, email: EmailMessage) -> MeetingExtraction:
        now = datetime.now(self.tz)
        user_prompt = (
            f"Current date/time: {now.strftime('%Y-%m-%d %H:%M')} "
            f"({now.strftime('%A')}), timezone {settings.timezone}.\n\n"
            f"--- EMAIL ---\n"
            f"From: {email.sender}\n"
            f"Subject: {email.subject}\n\n"
            f"{email.body[:6000]}\n"
            f"--- END EMAIL ---"
        )

        response = self.client.models.generate_content(
            model=settings.model,
            contents=user_prompt,
            config=types.GenerateContentConfig(
                system_instruction=_SYSTEM_PROMPT,
                response_mime_type="application/json",
                response_schema=MeetingExtraction,
                temperature=0.0,
            ),
        )

        # Preferred: SDK parses straight into the Pydantic model.
        result = getattr(response, "parsed", None)
        if isinstance(result, MeetingExtraction):
            logger.debug("Gemini extraction for %s: %s", email.id, result.model_dump())
            return result

        # Fallback: parse the raw JSON text defensively.
        data = json.loads(response.text)
        result = MeetingExtraction(**data)
        logger.debug("Gemini extraction (fallback parse) for %s: %s", email.id, result.model_dump())
        return result


# =========================================================================== #
# 8. AGENT (orchestration)
# =========================================================================== #
class MeetingSchedulingAgent:
    def __init__(self, dry_run: bool = False) -> None:
        settings.validate()
        creds = get_credentials()
        self.gmail = GmailClient(creds)
        self.calendar = CalendarClient(creds)
        self.extractor = GeminiExtractor()
        self.dry_run = dry_run

    def run(self, hours: Optional[int] = None, max_emails: Optional[int] = None) -> List[ProcessResult]:
        ids = self.gmail.list_recent_messages(hours=hours, max_results=max_emails)
        logger.info("Found %d message(s) in the last %sh.", len(ids), hours or settings.lookback_hours)
        results: List[ProcessResult] = []
        for mid in ids:
            try:
                email = self.gmail.get_message(mid)
                results.append(self._process_email(email))
            except Exception as exc:   # one bad email never aborts the batch
                logger.exception("Failed to process %s", mid)
                results.append(ProcessResult(mid, "?", "?", ProcessStatus.ERROR,
                                             f"{type(exc).__name__}: {exc}"))
        return results

    def _process_email(self, email: EmailMessage) -> ProcessResult:
        base = dict(email_id=email.id, sender=email.sender_email, subject=email.subject)

        # Rules layer is informational; Gemini is the decider ("always escalate").
        rules_say_meeting = looks_like_meeting(email.subject, email.body)

        try:
            ext = self.extractor.extract(email)
        except Exception as exc:
            logger.exception("Gemini extraction failed for %s", email.id)
            return ProcessResult(**base, status=ProcessStatus.ERROR, detail=f"LLM error: {exc}")

        if not ext.is_meeting_invitation:
            self._mark_processed(email)
            return ProcessResult(**base, status=ProcessStatus.NOT_A_MEETING,
                                 detail=f"rules={rules_say_meeting}; {ext.reasoning}")

        if ext.confidence < settings.min_confidence:
            return ProcessResult(**base, status=ProcessStatus.LOW_CONFIDENCE,
                                 detail=f"confidence {ext.confidence:.2f} < {settings.min_confidence}")

        # Mandatory: Date AND Time. Fail gracefully if either is missing.
        if not ext.date or not ext.time:
            missing = ", ".join(n for n, v in [("date", ext.date), ("time", ext.time)] if not v)
            return ProcessResult(**base, status=ProcessStatus.INVALID,
                                 detail=f"missing mandatory field(s): {missing}")

        return self._schedule_or_reject(email, ext, base)

    def _schedule_or_reject(self, email, ext, base) -> ProcessResult:
        try:
            start = self.calendar.build_start(ext.date, ext.time)
        except ValueError as exc:
            return ProcessResult(**base, status=ProcessStatus.INVALID, detail=f"bad date/time: {exc}")

        duration = ext.duration_minutes or settings.default_duration_min

        try:
            free = self.calendar.is_free(start, duration)
        except Exception as exc:
            logger.exception("Free/busy check failed for %s", email.id)
            return ProcessResult(**base, status=ProcessStatus.ERROR, detail=f"calendar error: {exc}")

        if free:
            if self.dry_run:
                return ProcessResult(**base, status=ProcessStatus.SCHEDULED,
                                     detail=f"[dry-run] would create {start.isoformat()} ({duration}m)")
            link = self.calendar.create_event(
                start=start, duration_min=duration,
                summary=email.subject or "Meeting",
                description=f"Auto-scheduled from email.\n\nOriginal:\n{email.body[:1000]}",
                location=ext.location,
                attendees=self._attendees(email, ext),
            )
            self._mark_processed(email)
            return ProcessResult(**base, status=ProcessStatus.SCHEDULED,
                                 detail=f"{start.isoformat()} ({duration}m) {link}")

        # Busy -> mandated Hebrew rejection.
        if self.dry_run:
            return ProcessResult(**base, status=ProcessStatus.REJECTED,
                                 detail=f"[dry-run] would reply '{REJECTION_MESSAGE}'")
        self.gmail.send_reply(email, REJECTION_MESSAGE)
        self._mark_processed(email)
        return ProcessResult(**base, status=ProcessStatus.REJECTED,
                             detail=f"slot busy; replied '{REJECTION_MESSAGE}'")

    @staticmethod
    def _attendees(email: EmailMessage, ext: MeetingExtraction) -> List[str]:
        emails = {email.sender_email} if email.sender_email else set()
        emails.update(p for p in ext.participants if "@" in p)
        return sorted(e for e in emails if e)

    def _mark_processed(self, email: EmailMessage) -> None:
        if not self.dry_run:
            self.gmail.mark_as_read(email.id)


# =========================================================================== #
# 9. CLI
# =========================================================================== #
def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    if not verbose:
        logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)


def cli() -> int:
    parser = argparse.ArgumentParser(description="AI meeting-scheduling agent (Gmail + Calendar + Gemini).")
    parser.add_argument("--hours", type=int, default=settings.lookback_hours,
                        help=f"Look-back window in hours (default {settings.lookback_hours}).")
    parser.add_argument("--max", type=int, default=settings.max_emails,
                        help=f"Max emails to process (default {settings.max_emails}).")
    parser.add_argument("--dry-run", action="store_true",
                        help="Read + classify + extract, but do not create events or send replies.")
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose (DEBUG) logging.")
    args = parser.parse_args()

    _setup_logging(args.verbose)

    try:
        agent = MeetingSchedulingAgent(dry_run=args.dry_run)
    except Exception as exc:
        print(f"Startup failed: {exc}", file=sys.stderr)
        return 1

    results = agent.run(hours=args.hours, max_emails=args.max)

    print("\n" + "=" * 72)
    print(f"Processed {len(results)} email(s){'  [DRY-RUN]' if args.dry_run else ''}:")
    print("=" * 72)
    for r in results:
        print(r)

    counts: dict[str, int] = {}
    for r in results:
        counts[r.status.value] = counts.get(r.status.value, 0) + 1
    print("-" * 72)
    print("Summary:", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "nothing to do")

    return 1 if counts.get(ProcessStatus.ERROR.value) else 0


if __name__ == "__main__":
    raise SystemExit(cli())

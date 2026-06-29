# PRD — AI Meeting Scheduling Agent

## 1. Overview

An autonomous agent that connects to a user's **Gmail** and **Google Calendar**
accounts to automatically schedule meetings that arrive as **free-text emails**
(not formal `.ics` calendar invites).

The agent reads recent mail, uses an LLM to decide whether a message is a
meeting request and to extract the meeting details, checks the calendar for a
conflict, and then either **creates the event** or **replies to the sender**
that the meeting cannot take place.

## 2. Goals

| # | Goal |
|---|------|
| G1 | Read only emails from the **last 48 hours** using an efficient Gmail query. |
| G2 | Reliably distinguish a free-text meeting request from any other email. |
| G3 | Extract **Date, Time, Participants, Location** from the free text via an LLM. |
| G4 | Check Google Calendar availability for the extracted slot. |
| G5 | Create the calendar event when the slot is free. |
| G6 | Reply `"לא ניתן לקיים את הפגישה"` to the sender when the slot is busy. |
| G7 | Treat **Date** and **Time** as mandatory; fail gracefully (do not schedule) if missing. |
| G8 | Secure OAuth 2.0 token flow with automatic refresh. |

## 3. Non-Goals

- Parsing native `.ics` / formal Google Calendar invitations (handled by Google already).
- Multi-account / multi-tenant support.
- A web UI — this is a CLI / scheduled-job agent.
- Negotiating alternative times when busy (we only send the fixed rejection message).
- Resolving attendee email addresses beyond what the email text/headers provide.

## 4. Users & Use Cases

**Primary user:** an individual professional who receives informal meeting
requests by email ("Can we meet Tuesday at 3pm in the Tel Aviv office?") and
wants them placed on the calendar automatically.

**Use case A — happy path:** free-text request with a clear date & time, slot is
free → event is created and the requester is implicitly accommodated.

**Use case B — conflict:** free-text request collides with an existing event →
the sender receives the Hebrew rejection reply.

**Use case C — non-meeting:** newsletter / receipt / general email → ignored.

**Use case D — incomplete request:** "Let's meet sometime next week" (no
concrete time) → flagged invalid, **not** scheduled, optionally logged.

## 5. Functional Requirements

### FR1 — Email ingestion
- Query Gmail with `after:<epoch-48h-ago>` (precise 48-hour window) limited to the inbox.
- Default to unread + recent; the window is configurable.
- Parse sender, subject, plaintext body, `Message-ID`, and `threadId`.

### FR2 — Hybrid classification (rules + LLM)
- A cheap **keyword pre-filter** scores each email for meeting-likelihood.
- The pre-filter never *finally* rejects on its own (keyword rules are ~40% accurate);
  it only decides whether to spend an LLM call, and low-scoring mail can still be
  escalated when configured. The **LLM makes the final intent decision**.

### FR3 — LLM extraction (structured output)
- The LLM returns a typed object: `is_meeting_invitation`, `date`, `time`,
  `participants[]`, `location`, `duration_minutes?`, `confidence`, `reasoning`.
- Relative dates ("tomorrow", "next Tuesday") are resolved against the current
  date/time + timezone passed into the prompt.

### FR4 — Validation
- If `is_meeting_invitation` is true but `date` **or** `time` is missing →
  status `INVALID` → do not schedule.

### FR5 — Availability check
- Use the Calendar **FreeBusy** API for the `[start, start+duration]` window.
- Default duration = 60 min (configurable) when the email omits it.

### FR6 — Action
- **Free** → `events.insert` with summary, description (original snippet),
  start/end, attendees, location.
- **Busy** → `messages.send` a reply on the original thread with body
  exactly `"לא ניתן לקיים את הפגישה"`.

### FR7 — Auth
- `credentials.json` (OAuth client) is assumed present.
- `token.json` is created via local-server flow on first run and **refreshed
  automatically** when expired.

## 6. Edge Cases & Design Choices

| Case | Behavior |
|------|----------|
| Missing date or time | `INVALID`, never scheduled (mandatory fields). |
| Ambiguous / non-meeting text | LLM returns `is_meeting_invitation = false` → skipped. |
| LLM low confidence | Configurable threshold; below it → flagged, not scheduled. |
| Calendar API / network error | Caught, logged, email left unprocessed for next run. |
| LLM/JSON parse error | Caught, treated as `ERROR`, email skipped (no crash). |
| Timezone | Single configurable timezone (default `Asia/Jerusalem`). |
| Idempotency | Processed messages can be marked read / labeled to avoid re-processing. |
| `--dry-run` | Classify & extract but perform no calendar/email writes. |

## 7. Success Metrics

- ≥ 95% correct meeting/non-meeting classification on the test emails.
- 0 events created for `INVALID` or non-meeting emails.
- 100% of busy-slot meetings produce the exact Hebrew reply string.

## 8. Tech Stack

- Python 3.10+, dependency management via **uv** (`pyproject.toml`).
- `google-api-python-client`, `google-auth-oauthlib`, `google-auth-httplib2`.
- LLM: **Google Gemini** (free tier) via the **`google-genai`** SDK with **pydantic**
  for structured outputs.

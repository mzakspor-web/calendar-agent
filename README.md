# AI Meeting-Scheduling Agent (Gmail + Calendar + free Gemini)

A **live** agent that connects to real **Gmail** and **Google Calendar** via
OAuth 2.0 and schedules meetings arriving as **free-text emails** (not formal
calendar invites). Free-text extraction is done by the **free Google Gemini API**
— no paid Anthropic key required.

For each email from the last **48 hours**, the agent:

1. **Scans** recent inbox mail with an efficient `after:<epoch>` Gmail query.
2. **Classifies** it (keyword rules + Gemini) — free-text meeting vs. anything else.
3. **Extracts** Date, Time, Participants, Location with Gemini (structured JSON).
4. **Checks** Google Calendar availability (FreeBusy) for that slot.
5. **Creates** the event if free, **or** **replies** `לא ניתן לקיים את הפגישה` if busy.

Missing **Date** or **Time** (both mandatory) → flagged `INVALID`, never scheduled.

---

## Requirements

- Python **3.10+** and [`uv`](https://docs.astral.sh/uv/)
- A Google Cloud OAuth **Desktop** client (`credentials.json`)
- A **free Gemini API key** — https://aistudio.google.com/apikey (no credit card)

## Setup

1. **Install dependencies**

   ```bash
   uv sync
   ```

2. **Google OAuth** — In Google Cloud Console: create a project, enable the
   **Gmail API** and **Google Calendar API**, configure the OAuth consent screen,
   create an **OAuth client ID** of type *Desktop app*, download the JSON and save
   it as `credentials.json` in the project root.

3. **Gemini key + config**

   ```bash
   cp .env.example .env
   # edit .env and set GEMINI_API_KEY (free, from Google AI Studio)
   ```

## Usage

```bash
uv run main.py             # scan last 48h and act (create events / send replies)
uv run main.py --dry-run   # read + classify + extract, but make NO changes
uv run main.py --hours 24 --verbose
```

On the **first run** a browser opens for Google consent; the resulting
`token.json` is saved and reused, and **refreshed automatically** when it expires.

### CLI flags

| Flag | Default | Description |
|------|---------|-------------|
| `--hours N` | 48 | Look-back window in hours. |
| `--max N` | 25 | Max emails per run. |
| `--dry-run` | off | Read/classify/extract only; no writes. |
| `-v, --verbose` | off | DEBUG logging. |

## Configuration (`.env`)

| Variable | Default | Meaning |
|----------|---------|---------|
| `GEMINI_API_KEY` / `GOOGLE_API_KEY` | — | Free Gemini key (**required**). |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Free-tier model. |
| `MEETING_AGENT_LOOKBACK_HOURS` | `48` | Scan window. |
| `MEETING_AGENT_DEFAULT_DURATION_MIN` | `60` | Duration when unspecified. |
| `MEETING_AGENT_TIMEZONE` | `Asia/Jerusalem` | Timezone for dates/events. |
| `MEETING_AGENT_MIN_CONFIDENCE` | `0.6` | Min confidence to act. |
| `MEETING_AGENT_CALENDAR_ID` | `primary` | Calendar to use. |
| `MEETING_AGENT_MAX_EMAILS` | `25` | Per-run cap. |

## How it works

`main.py` is organized in workflow order:

| Section | Responsibility |
|---------|----------------|
| 1. Config | env-driven settings, scopes, paths |
| 2. Models | `MeetingExtraction` (Pydantic), status enum, `ProcessResult` |
| 3. OAuth | `token.json` create / refresh |
| 4. Gmail client | list / fetch / send / mark-read |
| 5. Calendar client | FreeBusy + create event |
| 6. Prefilter | keyword rules layer (EN + HE) |
| 7. Gemini extractor | structured JSON extraction via `response_schema` |
| 8. Agent | workflow orchestration |
| 9. CLI | flags + summary |

**Hybrid classification:** keyword rules are only ~40% accurate, so they act as a
cheap signal; **Gemini is the decision-maker**, returning a typed object
(`is_meeting_invitation`, date, time, participants, location, confidence,
reasoning) via the SDK's `response_schema=MeetingExtraction`. Relative dates
("tomorrow", "next Tuesday") are resolved against the current date/time + timezone
passed in the prompt.

## Outcomes per email

| Status | Meaning |
|--------|---------|
| `SCHEDULED` | Slot free → event created. |
| `REJECTED` | Slot busy → Hebrew rejection sent. |
| `NOT_A_MEETING` | Not a meeting request. |
| `INVALID` | Missing mandatory Date/Time. |
| `LOW_CONFIDENCE` | Below confidence threshold. |
| `ERROR` | Handled exception (logged, batch continues). |

## Test it with two emails

Send yourself (or have someone send) these, then run `uv run main.py --dry-run`:

**A — valid free-text request (gets scheduled if the slot is free):**
> Subject: Coffee next week?
> Hi! Let's meet next Tuesday at 15:00 at the Tel Aviv office to sync on Q3. — Dana

**B — ordinary email (ignored):**
> Subject: 50% off everything this weekend!
> Don't miss our biggest sale of the year. Shop now and save big!

A → `SCHEDULED` (or `REJECTED` if you're busy then); B → `NOT_A_MEETING`.

## Security notes

- `credentials.json`, `token.json`, and `.env` are git-ignored — keep them private.
- OAuth scopes are minimal: `gmail.modify`, `gmail.send`, `calendar`.
- Run `--dry-run` first to verify behavior before granting write actions.
- The Gemini **free tier** is rate-limited; the agent makes one call per candidate email.

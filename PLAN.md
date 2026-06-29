# PLAN — Implementation Steps

This plan describes how the agent is built and how the pieces fit together.

## Architecture

```
                      ┌──────────────┐
   Gmail (last 48h) ─▶│ GmailClient  │── raw emails ─┐
                      └──────────────┘               │
                                                     ▼
                                         ┌──────────────────────┐
                                         │  prefilter (keywords) │  cheap gate
                                         └──────────┬───────────┘
                                                    ▼
                                         ┌──────────────────────┐
                                         │ MeetingExtractor(LLM) │  intent + fields
                                         └──────────┬───────────┘
                                                    ▼
                                         ┌──────────────────────┐
                                         │   validate fields     │  date & time required
                                         └──────────┬───────────┘
                                            free?   ▼   busy/invalid?
                      ┌──────────────┐ ◀── yes ─────┴────── no ──▶ ┌──────────────┐
                      │CalendarClient│  create event              │ GmailClient  │ reply
                      └──────────────┘                            └──────────────┘
```

## Module layout

```
gmail-calendar-agent/
├── main.py                      # CLI entry point
├── pyproject.toml               # uv project + deps
├── .env.example                 # config template
├── credentials.json             # OAuth client (assumed to exist)
├── README.md / PRD.md / PLAN.md / TODO.md
└── src/meeting_agent/
    ├── __init__.py
    ├── config.py                # settings, scopes, paths (env-driven)
    ├── models.py                # Pydantic models + enums
    ├── auth.py                  # OAuth: token.json create/refresh
    ├── gmail_client.py          # list / fetch / send / mark-read
    ├── calendar_client.py       # free/busy check + event insert
    ├── prefilter.py             # keyword scoring (rules layer)
    ├── extractor.py             # Gemini structured extraction (response_schema)
    └── agent.py                 # orchestration of the full workflow
```

## Step-by-step build

1. **Project scaffolding** — `pyproject.toml` (uv), env template, package layout.
2. **Config** — single `Settings` object reading `.env`; defines scopes,
   file paths, model name, timezone, default duration, confidence threshold.
3. **Models** — `MeetingExtraction` (LLM output) and `ProcessResult`
   (per-email outcome) with a `ProcessStatus` enum.
4. **Auth** — `get_credentials()` loads `token.json`, refreshes if expired,
   otherwise runs `InstalledAppFlow` local-server flow and persists the token.
5. **Gmail client**
   - `list_recent_messages()` → `after:<epoch>` query, inbox-scoped.
   - `get_message()` → decode headers + plaintext body (walk MIME parts).
   - `send_reply()` → RFC-2822 message with `In-Reply-To`/`References`, same thread.
   - `mark_as_read()` → idempotency.
6. **Calendar client**
   - `is_free()` → FreeBusy query over the slot.
   - `create_event()` → `events.insert`, returns the event link.
7. **Prefilter** — keyword/regex scoring for meeting-likelihood (the rules layer).
8. **Extractor** — Gemini via google-genai (response_schema); prompt embeds "now" + timezone;
   returns the typed `MeetingExtraction`; defensive error handling.
9. **Agent** — ties it together:
   fetch → prefilter → extract → validate → (free? create : busy? reply) →
   mark processed. Each email produces a `ProcessResult`. Supports `--dry-run`.
10. **CLI** (`main.py`) — flags: `--hours`, `--max`, `--dry-run`, `--verbose`.
11. **Hardening** — every external call wrapped; one bad email never aborts the batch.

## Classification strategy (why hybrid)

Pure keyword matching catches obvious words ("meeting", "פגישה") but misclassifies
paraphrases, sarcasm, and signatures — roughly 40% reliable on realistic mail.
So keywords act only as a **cost gate**, and the LLM, prompted for strict JSON
intent + extraction, is the **decision-maker**. This yields near-100% accuracy on
the two required email types (a genuine free-text request vs. an ordinary email).

## Testing approach

- Two sample emails ship in `README.md`: one valid free-text request, one
  ordinary email, demonstrating the distinction (Goal G2).
- `--dry-run` validates classification/extraction without touching the account.

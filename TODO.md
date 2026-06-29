# TODO — Task Tracker

Legend: `[x]` done · `[ ]` pending · `[~]` optional / future

## Documentation
- [x] PRD.md — product requirements
- [x] PLAN.md — architecture & build steps
- [x] TODO.md — this tracker
- [x] README.md — setup & usage

## Project setup
- [x] `pyproject.toml` for `uv`
- [x] `.env.example` config template
- [x] `.gitignore` (keep secrets/tokens out of git)
- [x] package layout `src/meeting_agent/`

## Core modules
- [x] `config.py` — settings, scopes, paths
- [x] `models.py` — Pydantic models + status enum
- [x] `auth.py` — OAuth flow + token refresh
- [x] `gmail_client.py` — list / fetch / send / mark-read
- [x] `calendar_client.py` — free/busy + create event
- [x] `prefilter.py` — keyword rules layer
- [x] `extractor.py` — LLM structured extraction
- [x] `agent.py` — workflow orchestration
- [x] `main.py` — CLI entry point

## Workflow requirements (from spec)
- [x] Scan emails from the last 48h via efficient query
- [x] Distinguish free-text meeting request vs. other email (≥2 types)
- [x] LLM extracts Date / Time / Participants / Location
- [x] Check Google Calendar availability
- [x] Create event when free
- [x] Reply `"לא ניתן לקיים את הפגישה"` when busy
- [x] Mandatory Date & Time → fail gracefully if missing
- [x] Hybrid rules + LLM classification
- [x] OAuth token-based flow with auto-refresh
- [x] `--dry-run` mode

## Robustness
- [x] Per-email try/except so one failure can't abort the batch
- [x] Graceful handling of LLM/JSON errors
- [x] Graceful handling of Google API/network errors
- [x] Idempotency via mark-as-read

## Future / optional
- [~] Persist a processed-message ledger (DB) instead of read-flag
- [~] Propose alternative slots when busy
- [~] Resolve attendee emails via Contacts/People API
- [~] Unit tests with mocked Google + LLM clients
- [~] Containerize + schedule (cron / systemd timer)

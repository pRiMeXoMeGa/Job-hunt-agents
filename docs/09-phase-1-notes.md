# 09 · Phase 1 Implementation Notes

> Status: **In review** · Built 1 Dec 2026

## 1. What Phase 1 delivers

| Area | Delivered | Code |
|------|-----------|------|
| Telegram bot | Polling (your computer) and webhook (cloud) modes, user allowlist, inline buttons, file upload, long-message splitting | `app/channels/telegram.py` |
| Orchestrator | Commands, buttons, onboarding flow, company intake, scan pipeline | `app/orchestrator/` |
| Memory Manager | Full write path (source gate → pre-filter → extract → normalize → score → reconcile → commit), read path (profile block, preferences, scoped values), confirm / undo / forget / export, encryption of S2/S3 values at rest | `app/memory/`, `app/db/crypto.py` |
| Profile Agent | PDF / DOCX / TXT resume → structured profile → memories, summary + confirmation | `app/agents/profile_agent.py` |
| Discovery Agent | ATS detection from URL or embedded board, Greenhouse / Lever / Ashby public APIs, new / changed / closed tracking | `app/agents/discovery/` |
| Matching Agent | Hard filters → overlap pre-check (skips the LLM for unrelated jobs) → LLM rubric with code-computed score and labels | `app/agents/matching/` |
| Concierge | Job cards with Apply / Skip / Details, skip reasons recorded as episodes, quiet hours (22:00–08:00 Dubai) with an outbox | `app/agents/concierge.py` |
| LLM gateway | LiteLLM, per-task model + fallback, JSON parsing with retry, monthly budget cap, cost tracking | `app/llm/` |
| Storage | MongoDB Atlas store + in-memory store with the same interface | `app/db/` |
| Scheduler | Re-scan check every 15 min (companies older than 24 h), outbox flush every 5 min, catch-up after sleep | `app/runtime/scheduler.py` |
| Packaging | Dockerfile (amd64 + arm64), docker compose, `.env.example`, `--check` mode | root |
| Tests | 91 tests: memory rules, secrets, poisoning, parsers, filters, scoring, quiet hours, full chat flow | `tests/` |

**In Phase 1, "Apply" saves the job to your shortlist** (`/shortlist`) and gives you the link. Automatic form filling is Phase 2.

## 2. Deviations from the design (for your review)

| Design said | Phase 1 does | Why | When it changes |
|-------------|--------------|-----|-----------------|
| LangGraph for orchestration (D2) | A plain async router with explicit onboarding state | Phase 1 flows are short request/reply. LangGraph's value is pausing and resuming long workflows, which arrives with the Phase 2 approval flow. | Phase 2 |
| Redis + Arq task queue, separate `api` / `worker` services | One process. Scans run as background asyncio tasks. Work is re-derived from the database (overdue scans), so nothing is lost on restart. | Fewer moving parts on your computer. No Redis to install. | When moving to managed containers, if needed |
| Embedding-based pre-rank (vector search) | Title/skill word-overlap pre-check | Same purpose (skip obvious mismatches cheaply) with no embedding cost or index to manage | Phase 3, if match quality needs it |
| Free-form memory similarity by embeddings | Word-overlap similarity | Deterministic and free. Most memory is keyed, so this rarely matters. | When the answer bank grows (Phase 2–4) |
| Resumes in GridFS | Stored as binary inside the `documents` collection (10 MB limit) | Resumes are small. GridFS will be used for screenshots in Phase 2. | Phase 2 |
| LLM intent router | Rules for commands, buttons, files and careers links. Everything else goes to the Memory Manager. | Cheaper and predictable. Natural-language commands ("show my matches") can be added later. | Later, if useful |

## 3. Verified vs. not yet verified

Verified here by the test suite (with stand-ins for the AI model, the database, the job sites and Telegram):
* All memory rules in docs/04: conflicts, history, undo, forget, list add/remove, special-category consent, secrets, untrusted sources.
* ATS parsing against realistic JSON samples, change detection, unsupported and failure reporting.
* Filters, scoring, labels, digest de-duplication, quiet hours, the full onboarding → scan → digest → skip flow.

**Not yet verified against the live services**, because this build environment has no internet access. Please watch the first run:
* the Telegram library calls (`app/channels/telegram.py`)
* the MongoDB Atlas store (`app/db/mongo.py`)
* the LiteLLM calls (`app/llm/gateway.py`)
* the live Greenhouse / Lever / Ashby endpoints (formats match their public docs, but real boards can differ)
* the Docker image build

`python -m app.main --check` verifies configuration and the database connection before the first real run.

## 4. Phase 1 exit criteria (from the roadmap)

| Criterion | How to check |
|-----------|--------------|
| Resume → profile in under 2 minutes | Send your resume, time the summary |
| 10 companies scanned | Send 10 careers links (Greenhouse / Lever / Ashby boards), then `/companies` |
| Digest with reasons | Matches arrive as cards with ✓ reasons and △ gaps |
| Memory test-set targets met | Unit suite passes. A live test set of ~100 real messages should be collected during your first week of use. |

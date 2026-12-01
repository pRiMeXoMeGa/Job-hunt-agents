# 09 · Phase 1 Implementation Notes

> Status: **In live testing** · Built 1 Dec 2026 · Updated 1 Dec 2026 with the first round of improvements (§2)

## 1. What Phase 1 delivers

| Area | Delivered | Code |
|------|-----------|------|
| Telegram bot | Polling (your computer) and webhook (cloud) modes, user allowlist, inline buttons, file upload, long-message splitting | `app/channels/telegram.py` |
| Orchestrator | Commands, buttons, onboarding flow, company intake, scan pipeline, run-cost reporting | `app/orchestrator/` |
| Memory Manager | Full write path (source gate → pre-filter → extract → normalize → score → reconcile → commit), read path (profile block, preferences, scoped values), confirm / undo / forget / export, encryption of S2/S3 values at rest | `app/memory/`, `app/db/crypto.py` |
| Profile Agent | PDF / DOCX / TXT resume → structured profile → memories, summary + confirmation | `app/agents/profile_agent.py` |
| Discovery Agent | ATS detection from URL or embedded board, Greenhouse (US + EU) / Lever / Ashby public APIs, new / changed / closed tracking, salary and posting date, slim records for old jobs | `app/agents/discovery/` |
| Matching Agent | Age window → hard filters → overlap pre-check (skips the LLM for unrelated jobs) → LLM rubric with a job-specific profile, code-computed score and labels | `app/agents/matching/`, `app/memory/relevance.py` |
| Concierge | Job cards with posting date, salary, Apply / Skip / Details; skip reasons recorded as episodes; quiet hours (22:00–08:00 Dubai) with an outbox | `app/agents/concierge.py` |
| LLM gateway | LiteLLM, one-line `LLM_MODEL` or per-task models, fallbacks, models without keys skipped, JSON parsing with retry, monthly budget cap | `app/llm/gateway.py` |
| Cost monitoring | Every call recorded (task, model, tokens, USD); cost line at the end of each run; `/cost` report | `app/llm/usage.py` |
| Storage | MongoDB Atlas store + in-memory store with the same interface | `app/db/` |
| Scheduler | Re-scan check every 15 min (companies older than 24 h), outbox flush every 5 min, catch-up after sleep | `app/runtime/scheduler.py` |
| Packaging | Dockerfile (amd64 + arm64), docker compose, `.env.example`, `--check` mode | root |
| Tests | 117 tests: memory rules, secrets, poisoning, resume reading, parsers, salary, filters, relevance, scoring, quiet hours, costs, clean-up, full chat flow | `tests/` |

**In Phase 1, "Apply" saves the job to your shortlist** (`/shortlist`) and gives you the link. Automatic form filling is Phase 2.

### Chat commands

| Command | What it does |
|---------|--------------|
| `/start`, `/help` | Start onboarding / list commands |
| `/profile` | What the bot knows about your background |
| `/memory`, `/memory show <area>` | Everything remembered (sensitive values masked) / reveal one area |
| `/forget <thing>`, `/forget everything` | Delete memories (asks before deleting everything) |
| `/export` | All memories as JSON |
| `/add <list>` or just send careers links | Track companies |
| `/companies` | Tracked companies and their last scan result |
| `/forgetcompany <name>` (alias `/remove`) | Stop tracking one company and delete its jobs, matches, pending cards and skip/shortlist history (asks first) |
| `/forgetcompanies` | The same for every company (asks first) |
| `/scan` | Re-check all companies now |
| `/matches`, `/shortlist` | Recent matches / jobs you tapped Apply on |
| `/maxage <days>` | Only show roles posted in the last N days (1–60, default 3) |
| `/cost` | AI spend today and this month, by task |
| `/pause`, `/resume` | Stop / restart scanning and notifications |

## 2. Improvements after the first live run (1 Dec 2026)

### 2.1 AI model setup
* **`LLM_MODEL`** in `.env` sets one model for every task (e.g. `gemini/gemini-3.6-flash`). Leave it empty to use the per-task models in `app/llm/config.yaml`.
* Models whose provider key isn't set are skipped instead of failing. `--check` reports them.
* `litellm.drop_params` removes settings a model doesn't support (this caused an `UnsupportedParamsError` on the first run).

### 2.2 Job discovery
* **Greenhouse EU boards** (`job-boards.eu.greenhouse.io`) are supported, with automatic US/EU fallback.
* **Posting date** is read from every board (Greenhouse `first_published`, Lever `createdAt`, Ashby `publishedAt`).
* **Salary range**, when the employer publishes one:
  * Ashby: requested with `includeCompensation=true` (structured min / max / currency / interval).
  * Lever: `salaryRange`, or the employer's salary note.
  * Greenhouse: pay ranges appear inside the job description, so they're read from there.
  * Any board: a clear range in the description text, e.g. "AED 25,000 – 30,000 per month". Only explicit ranges with a currency are accepted. Single figures and "competitive salary" are ignored.

### 2.3 Age window and slim records
* Only roles posted in the last **3 days** (`MAX_JOB_AGE_DAYS`, or `/maxage N` in chat) are scored and sent. Roles without a posting date are kept. Older roles never reach the AI, so they cost nothing.
* The job boards have no "posted since" filter, so each scan still downloads the full list (one request per company) and filters locally.
* **Slim records:** jobs older than the window are stored without their description (title, date, link and fingerprint only, under 0.5 KB instead of 5–20 KB) so the 512 MB free Atlas tier lasts. Jobs you were shown as cards keep their details so ℹ️ Details keeps working.
* **Widening the window** (e.g. `/maxage 3` → `/maxage 14`) re-downloads each board, restores details for jobs now inside the window, scores them and sends matches. Jobs already scored are not scored again. Narrowing only saves the setting.
* Scans also pick up stored jobs that were never scored.

### 2.4 Job cards
Cards and ℹ️ Details now show:
```
🗓 Posted 2 days ago            (Dubai time: today / yesterday / N days ago / on 20 Nov 2026)
💰 AED 25,000–30,000 / month    (only when the employer publishes a range)
```
If the board gives no date, the card says "Posting date not given". No 💰 line means no published salary.

### 2.5 Resume reading
| Before | Now |
|--------|-----|
| Links behind clickable words (LinkedIn, GitHub, Portfolio) were lost | Links inside PDF and DOCX files are read and given to the AI. LinkedIn and GitHub profile links are also filled in by code if the AI misses them. |
| "Immediate Joiner" ignored | Stated availability is saved as notice period (`Immediate Joiner` = 0 days, `30 days notice` = 30) |
| Personal projects dropped | Saved as `experience.projects` (name, summary, tech, link) |
| Certifications dropped | Saved as `education.certifications` (name, issuer, year, link) |
| Up to 4 bullets per role | Every bullet per role (up to 10) |
| Matching saw the first 2 bullets per role | Matching sees, **per job**, the 3 most relevant bullets per role, the most relevant projects and matching skills first (word overlap with light stemming, no extra AI cost). `/profile` still shows the short version. |

Your own chat statements still win over the resume (e.g. "my notice period is 30 days" replaces the 0 read from "Immediate Joiner").

### 2.6 Cost monitoring
* Every model call is stored in `llm_usage` with task, model, input/output tokens and USD.
* **End of each run** (scan or resume upload): `💸 AI cost for this scan: $0.0123 · 14 calls · 23.4k tokens`. Turn off with `SHOW_RUN_COST=false`. Silent scheduled scans that send nothing else stay silent.
* **`/cost`**: today, this month against `LLM_MONTHLY_BUDGET_USD`, and a breakdown by task.
* **Prices:** LiteLLM's price list, or your own via `LLM_PRICE_INPUT_PER_1M` / `LLM_PRICE_OUTPUT_PER_1M` (USD per million tokens). Calls with no known price are flagged, count as $0 and don't use up the budget. On Gemini's free tier, leave the price lines empty (real cost is $0).
* Gemini 3.6 / 3.7 / 3.8 Flash were $0.75 input / $3.75 output per 1M tokens through 31 Dec 2026, rising to $1.50 / $7.50 from 1 Jan 2027. Check Google's pricing page before relying on these.

### 2.7 Company clean-up
* `/forgetcompany <name>` and `/forgetcompanies` permanently delete the company, its jobs, match scores, unsent job cards and episodes like "Skipped X at <company>". Profile and preferences are untouched. Both ask for confirmation, and deletion waits for any running scan so jobs can't be re-added.

### 2.8 New settings (`.env`)
| Setting | Default | Purpose |
|---------|---------|---------|
| `LLM_MODEL` / `LLM_FALLBACK_MODEL` | empty | One model (and backup) for every task |
| `MAX_JOB_AGE_DAYS` | 3 | Age window for roles |
| `SHOW_RUN_COST` | true | Cost line at the end of each run |
| `LLM_PRICE_INPUT_PER_1M` / `LLM_PRICE_OUTPUT_PER_1M` | empty | Your model's prices for exact costs |

## 3. Deviations from the design (for your review)

| Design said | Phase 1 does | Why | When it changes |
|-------------|--------------|-----|-----------------|
| LangGraph for orchestration (D2) | A plain async router with explicit onboarding state | Phase 1 flows are short request/reply. LangGraph's value is pausing and resuming long workflows, which arrives with the Phase 2 approval flow. | Phase 2 |
| Redis + Arq task queue, separate `api` / `worker` services | One process. Scans run as background asyncio tasks. Work is re-derived from the database (overdue scans), so nothing is lost on restart. | Fewer moving parts on your computer. No Redis to install. | When moving to managed containers, if needed |
| Embedding-based pre-rank and resume chunks for RAG | Word-overlap pre-check, and word-overlap selection of the most relevant bullets per job | Same purpose with no embedding cost or index to manage | Phase 3, if match quality needs it |
| Free-form memory similarity by embeddings | Word-overlap similarity | Deterministic and free. Most memory is keyed, so this rarely matters. | When the answer bank grows (Phase 2–4) |
| Resumes in GridFS | Stored as binary inside the `documents` collection (10 MB limit) | Resumes are small. GridFS will be used for screenshots in Phase 2. | Phase 2 |
| LLM intent router | Rules for commands, buttons, files and careers links. Everything else goes to the Memory Manager. | Cheaper and predictable. Natural-language commands ("show my matches") can be added later. | Later, if useful |
| Expected salary per country (`conversions: true` with flag) | One global expected salary; a value can be scoped to a single country, but not to regions like "Europe" | Not used on forms until Phase 2 | Salary-per-region work, before Phase 2 |

## 4. Verified vs. not yet verified

Verified by the test suite (with stand-ins for the AI model, the database, the job sites and Telegram):
* All memory rules in docs/04: conflicts, history, undo, forget, list add/remove, special-category consent, secrets, untrusted sources.
* Resume reading: hidden PDF/DOCX links, availability, projects, certifications, every bullet kept.
* ATS parsing against realistic JSON samples, Greenhouse EU fallback, salary extraction, change detection, slim records, unsupported and failure reporting.
* Filters, age window, relevance selection, scoring, labels, digest de-duplication, quiet hours, cost tracking, company clean-up, and the full onboarding → scan → digest → skip flow.

Confirmed on the first live run (your computer, 1 Dec 2026):
* Docker image build, Telegram polling, MongoDB Atlas connection, LiteLLM reaching the providers.

**Still to confirm live:**
* A full resume parse and job scoring with Gemini (after the `LLM_MODEL` fix)
* Real Greenhouse / Lever / Ashby boards end to end, including salary fields
* `/cost` figures against your Google AI Studio usage

`python -m app.main --check` verifies configuration, model keys and the database connection before a run.

## 5. Phase 1 exit criteria (from the roadmap)

| Criterion | How to check |
|-----------|--------------|
| Resume → profile in under 2 minutes | Send your resume, time the summary |
| 10 companies scanned | Send 10 careers links (Greenhouse / Lever / Ashby boards), then `/companies` |
| Digest with reasons | Matches arrive as cards with ✓ reasons and △ gaps |
| Memory test-set targets met | Unit suite passes. A live test set of ~100 real messages should be collected during your first week of use. |

## 6. Ideas discussed, not yet built
* **Salary per region:** expectations per country or region (UAE, GCC, Europe…); ask instead of converting currencies.
* **LinkedIn job alerts:** read LinkedIn alert emails from your inbox and find each job on the company's own board. The bot never reads LinkedIn itself (its User Agreement forbids automated access).

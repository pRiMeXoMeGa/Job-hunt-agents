# 01 · System Architecture

> Status: **Decisions recorded 1 Dec 2026** · Scope: design only, no implementation yet

## 1. Goals

| # | Goal | What "done" looks like |
|---|------|------------------------|
| G1 | Chat-first control | Everything is driven from a messaging app (Telegram first, WhatsApp/Slack pluggable). |
| G2 | Company → roles | Given a company + careers URL, list every open role and keep the list fresh. |
| G3 | Honest matching | Only surface roles that are a strong or good fit with the candidate's real background, with a written reason. |
| G4 | Apply on my behalf | Fill and submit applications using the stored resume and profile. |
| G5 | Ask, don't guess | Any detail the system doesn't know (or isn't sure of) is asked in chat, then remembered. |
| G6 | Two modes | **Review mode** (approve each submission) and **Auto mode** (submit within guardrails), switchable any time. |
| G7 | Smart memory | A Memory Manager decides what is worth remembering and classifies it as profile info, preference, reusable answer, event or know-how. |
| G8 | Model-agnostic | Any LLM provider (Claude, OpenAI, Gemini, …) per task, swappable by config. |

**Non-goals (v1):** scraping LinkedIn/Indeed, bypassing CAPTCHAs or bot protection, inventing experience, mass "spray and pray" applying.

## 2. High-level architecture

```mermaid
flowchart TB
    U["📱 You<br/>Telegram / WhatsApp / Slack"]

    subgraph CH["Channel Layer"]
        direction LR
        TA["Telegram adapter"]
        WA["WhatsApp Cloud API adapter"]
        SA["Slack adapter"]
        GW["Channel Gateway<br/>FastAPI webhooks"]
    end

    subgraph CORE["Orchestration Layer - LangGraph"]
        direction LR
        ORC["Orchestrator / Supervisor<br/>intent routing, mode + policy checks"]
        CON["Concierge Agent<br/>batched questions, digests, approvals"]
    end

    Q["Task Queue + Scheduler<br/>Redis + Arq / APScheduler"]

    subgraph AGENTS["Specialist Agents - queued workers"]
        direction LR
        PRO["Profile Agent"]
        DIS["Discovery Agent"]
        MAT["Matching Agent"]
        PREP["App Prep Agent"]
        APP["Applier Agent"]
    end

    subgraph MEM["Memory Manager - central service"]
        direction LR
        MW["Write path"]
        MR["Read path"]
        MC["Consolidator"]
    end

    subgraph PLAT["Platform Services"]
        direction LR
        LLM["LLM Gateway - LiteLLM<br/>Claude / OpenAI / Gemini"]
        BR["Browser Pool<br/>Playwright + browser-use"]
        VAULT["Secrets Vault"]
        OBS["Tracing + Audit"]
    end

    subgraph DATA["Data Layer"]
        direction LR
        MDB[("MongoDB Atlas<br/>docs + Vector Search")]
        FS[("File store<br/>resumes, screenshots")]
    end

    U <--> CH
    CH <--> CORE
    CORE --> Q
    Q --> AGENTS
    AGENTS -->|results / events| CORE
    CORE <-->|observe every message| MEM
    AGENTS <-->|propose facts / resolve fields| MEM
    AGENTS --> PLAT
    MEM --> LLM
    MEM <--> DATA
    AGENTS <--> DATA
```

### Layer responsibilities

| Layer | Responsibility | Key tech |
|-------|----------------|----------|
| **Channel layer** | Turn each platform's webhook into one standard `InboundMessage`, and one `OutboundMessage` back into platform format (text, buttons, files). Nothing else in the system knows which app you use. | FastAPI, python-telegram-bot, WhatsApp Cloud API, Slack Bolt |
| **Orchestration** | Understand what you want (intent), check mode and policies, start or resume workflows, and hold conversation state. | LangGraph (supervisor graph + checkpointer in MongoDB) |
| **Specialist agents** | Each does one job well and runs as a queued worker so slow work (crawling, form filling) never blocks the chat. | LangGraph sub-graphs, Arq workers |
| **Memory Manager** | The only component allowed to write long-term memory about you. Decides what to store, how to classify it and how to serve it back. See [04-memory-manager.md](04-memory-manager.md). | Python service + MongoDB + Atlas Vector Search |
| **Platform services** | Model routing and fallbacks, queues, browsers, secrets, tracing. | LiteLLM, Redis, Playwright, Vault / encrypted Mongo fields |
| **Data layer** | System of record. See [05-data-model.md](05-data-model.md). | MongoDB Atlas, GridFS/S3 |

## 3. The agents

| Agent | Triggered by | Reads | Writes | Model tier |
|-------|--------------|-------|--------|-----------|
| **Orchestrator** | Every inbound message, every agent result | Conversation state, settings | Tasks to queue, workflow state | Small and fast (intent classification) |
| **Concierge** | Agent needs to tell or ask you something | Pending questions, digests | Outbound messages, `pending_questions` | Small |
| **Profile Agent** | Resume upload, `/profile`, onboarding | Resume file | Candidate memories (through the Memory Manager only) | Mid (structured extraction) |
| **Discovery Agent** | New company added, schedule (e.g. every 24 h) | `companies` | `jobs` (normalized, de-duplicated) | Small (only for HTML extraction fallback) |
| **Matching Agent** | New or changed jobs | Profile block, preferences, `jobs` | `matches` (score, label, reasons, gaps) | Mid |
| **Application Prep Agent** | You tap **Apply**, or auto mode picks a match | Job, profile, answer bank | Application packet (field-value map, cover note), info requests | Mid / strong |
| **Applier Agent** | Packet ready (and approved in review mode) | Packet, vault (logins), ATS playbooks | Form submission, screenshots, `applications` status, procedural memory | Strong + vision |

Agent details, prompts and tools will be specified per agent at the start of development. The contracts above are what this design commits to.

### 3.1 Discovery strategy (cheapest reliable path first)

```mermaid
flowchart LR
    A["Company + careers URL"] --> B{"Detect ATS<br/>URL pattern, page scripts"}
    B -->|Greenhouse| G["Public Job Board API<br/>boards-api.greenhouse.io"]
    B -->|Lever| L["Public Postings API<br/>api.lever.co/v0/postings"]
    B -->|Ashby| AS["Public Posting API<br/>api.ashbyhq.com/posting-api"]
    B -->|Workable / SmartRecruiters / Recruitee| W["Their public widget APIs"]
    B -->|Workday / custom site| H["Headless browser crawl<br/>+ LLM structured extraction"]
    G --> N["Normalize to JobPosting"]
    L --> N
    AS --> N
    W --> N
    H --> N
    N --> D["Dedup by stable hash<br/>company + ATS id or URL"]
    D --> E["Diff vs last scan<br/>new / changed / closed"]
    E --> F[("jobs collection")]
```

Many ATS vendors publish keyless JSON job-board endpoints, which are far more stable than scraping HTML. The browser plus LLM path is the fallback for custom sites and Workday.

### 3.2 Matching (three stages, so it's cheap and explainable)

1. **Hard filters (no LLM):** location and remote rules, work authorization, seniority band, excluded companies and keywords. These come from *confirmed* preferences only.
2. **Semantic pre-rank:** embedding similarity between the job description and the profile summary, to drop obvious mismatches.
3. **LLM rubric scoring:** a structured score (0–100) on skills, years and seniority, domain, title alignment, and must-have gaps, with a short written reason.
   Labels: **Strong ≥ 80**, **Good 65–79**, **Stretch 50–64** (shown only if you opt in), below 50 hidden. Thresholds are configurable.

### 3.3 Operating modes

| | Review mode (default) | Auto mode |
|---|---|---|
| Shortlist | Digest with **Apply / Skip / Details** buttons | Same digest, marked "auto-queued" |
| Before submit | Summary + screenshot, waits for **✅ Submit / ✏️ Edit / ❌ Cancel** | Submits only if **every** auto-gate passes, otherwise falls back to review |
| Auto-gates | n/a | Score ≥ auto threshold (default 80) · all required fields resolved with high confidence · no special-category or free-text-essay fields left unreviewed · daily cap (e.g. 10) and per-company cap (e.g. 2 per 30 days) not hit · domain matches the company's known ATS |
| Kill switch | `/pause` stops all submissions instantly | same |

Switch with `/mode review` or `/mode auto`. Every change is logged in the audit log.

## 4. Pluggable model layer

All LLM calls go through one `LLMGateway` interface built on LiteLLM, which offers a single OpenAI-style API across Anthropic, OpenAI, Google and others. Models are chosen **per task** in config:

```yaml
llm:
  tasks:
    intent_router:      { model: "anthropic/claude-haiku-5-5",  fallback: "openai/gpt-mini-latest" }
    memory_extraction:  { model: "google/gemini-flash-latest",  fallback: "anthropic/claude-haiku-5-5" }
    resume_parsing:     { model: "anthropic/claude-sonnet-5-5" }
    job_matching:       { model: "openai/gpt-latest" }
    application_prep:   { model: "anthropic/claude-sonnet-5-5" }
    browser_applier:    { model: "anthropic/claude-opus-5-5",   needs_vision: true }
  embeddings:           { model: "voyage/voyage-3-large" }   # any provider; fixed per index
  budgets:
    monthly_usd_cap: 30
```

*(Model names are placeholders, to be fixed at build time.)* The embedding model must stay fixed for a vector index; changing it means re-embedding.

## 5. Deployment: your own computer

Decision (1 Dec 2026): **start** on your own computer with Docker Compose, then **move later** to managed containers or Oracle Cloud Free Tier (see §5.1). Everything is built so that move needs no code or data migration.

```mermaid
flowchart LR
    subgraph PC["Your computer - Docker Compose"]
        API["api: Orchestrator +<br/>Telegram long-polling bot"]
        WK["worker: Arq agents"]
        BRW["browser: Playwright Chromium"]
        RD[("Redis")]
    end
    ATLAS[("MongoDB Atlas free tier<br/>or Atlas Local container")]
    TG["Telegram Bot API"]
    LLMS["LLM providers"]
    API -->|long polling, outbound only| TG
    API <--> RD
    WK <--> RD
    WK --> BRW
    API <--> ATLAS
    WK <--> ATLAS
    WK --> LLMS
    API --> LLMS
```

* **No public URL needed.** The Telegram bot uses long polling: your computer asks Telegram for new messages, so nothing has to reach in from the internet. No port forwarding, no domain.
* **Database:** MongoDB Atlas free tier in the cloud (data survives if your computer dies, and Vector Search is built in). A fully offline option is the Atlas Local Docker image.
* **Only works while your computer is on and awake.** Messages you send while it's off are delivered when it wakes up, because Telegram queues them. The scheduler catches up on missed re-scans at startup. Set the computer not to sleep while plugged in, or accept the delay.
* **Browser:** Chromium runs inside the worker container. A "show browser" debug setting can run it visibly so you can watch the agent fill forms.
* **Secrets:** a `.env` file (never committed) for API keys. ATS logins are stored in the encrypted vault collection.
* **WhatsApp later (Phase 3):** WhatsApp needs a public webhook. At that point add a free Cloudflare Tunnel (or ngrok) container, or move to a small cloud VM ($5–15 a month). The code doesn't change.
* **Moving to a server later:** same `docker compose up` on any VM. See §5.1.

### 5.1 Later: moving to the cloud

```mermaid
flowchart LR
    S1["Stage 1 - now<br/>Your computer<br/>Docker Compose, Telegram polling"] --> S2{"Stage 2 - later"}
    S2 --> OCI["Oracle Cloud Free Tier<br/>Ampere A1 ARM VM<br/>same Docker Compose"]
    S2 --> MC["Managed containers<br/>api + worker as services<br/>managed Redis"]
    ATLAS[("MongoDB Atlas<br/>same database in every stage")]
    S1 --- ATLAS
    OCI --- ATLAS
    MC --- ATLAS
```

**Portability rules (applied from Phase 1, so moving is a redeploy, not a rewrite):**

| Rule | Why |
|------|-----|
| Use **MongoDB Atlas free tier from day one**, not a local database | The data never has to move. You point the new host at the same connection string. |
| Store files (resumes, screenshots) in **GridFS**, not the local disk | Containers on managed platforms lose their disk on redeploy |
| All settings come from **environment variables** (`.env` locally, platform secrets in the cloud) | Same image runs everywhere |
| Build **multi-architecture Docker images (amd64 + arm64)** | Oracle's free VMs are ARM (Ampere). Playwright's Chromium supports Linux arm64. |
| Telegram adapter supports **both long polling and webhook**, chosen by `TELEGRAM_MODE=polling or webhook` | Polling on your computer. Webhook in the cloud, where there's a public HTTPS address. |
| `api` and `worker` are separate services and stateless | Matches how managed platforms run web services and background workers |

**Option A: Oracle Cloud Free Tier**
* As of the Aug 2026 change, the Always Free ARM allowance is **2 OCPUs and 12 GB RAM** (previously 4 and 24). That's still plenty: one VM runs api + worker + Chromium + Redis.
* Runs the exact same `docker compose` file. It has a public IP, so WhatsApp webhooks work without a tunnel.
* Risks: Oracle can reclaim Always Free VMs it considers idle (very low CPU, network and memory use). Free ARM capacity is sometimes unavailable in busy regions. Oracle has changed the free limits before with little notice. Keep the setup reproducible (one script) so you can redeploy quickly.

**Option B: Managed containers**
* Run `api` (web service) and `worker` (background worker) as two services, plus the platform's managed Redis.
* Check before choosing a platform:
  * It allows **always-on** services (not ones that sleep when idle), because the scheduler and Telegram must stay up.
  * The worker gets at least **2 GB RAM** for Chromium.
  * Long-running background workers are supported.
* Usually a small monthly cost rather than free, but the least maintenance.

**Migration checklist (Stage 1 → 2):** build the multi-arch image → set environment secrets on the new host → switch `TELEGRAM_MODE` to `webhook` (or keep polling) → allowlist the new host's IP in Atlas → stop the local stack → start the cloud stack. No data migration is needed.

## 6. Key design decisions (decided 1 Dec 2026)

| ID | Decision | Why | Alternative considered |
|----|----------|-----|------------------------|
| D1 | Telegram first, channel-adapter pattern | Free, inline buttons, file upload, no 24 h window | WhatsApp first (cost + Meta setup), Twilio (adds a fee on top of Meta) |
| D2 | LangGraph for orchestration | Durable state, human-in-the-loop interrupts, MongoDB checkpointer and store integrations | CrewAI, plain asyncio |
| D3 | MongoDB Atlas as the only database (+ Vector Search) | You asked for MongoDB; one store for docs, memory and vectors | Postgres + pgvector, a separate vector DB |
| D4 | A dedicated Memory Manager service is the only writer of user memory | Consistent classification, prevents prompt-injected "memories" from web pages | Each agent writes its own memory (Letta-style self-editing) |
| D5 | Never hard-delete memory on update: supersede with time validity | Audit trail, undo, "what did I tell you before?" | Overwrite in place |
| D6 | Public ATS APIs before browser scraping | Stable, fast, within terms | Scrape everything with a browser |
| D7 | Review mode is the default, auto mode is opt-in with gates | Mistakes on real applications are costly and can't be undone | Auto by default |
| D8 | LiteLLM gateway with per-task model config | Provider-agnostic, fallbacks, cost tracking | Direct SDKs per provider |

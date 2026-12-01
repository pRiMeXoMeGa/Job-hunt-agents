# Job Hunt Agents

A chat-controlled, multi-agent system that finds roles matching your background on the careers pages of companies you choose, and applies to them on your behalf. A dedicated **Memory Manager** learns your details and preferences so it only asks you for things it doesn't know.

> **Status: Phase 1 built (foundation + Memory Manager), in review.** The bot reads your resume, learns your details, scans company job boards and sends matches on Telegram. Applying to jobs arrives in Phase 2.

## How it works (one paragraph)

You chat with a bot (Telegram first, WhatsApp/Slack pluggable). You upload your resume once and send a list of companies with their careers URLs. The **Discovery Agent** lists every open role (public ATS APIs first, browser crawl as fallback). The **Matching Agent** scores each role against your profile and sends you a shortlist with reasons. When you tap **Apply**, the **Prep Agent** resolves every form field from memory and asks you, in one batched message, only for what's missing. The **Applier Agent** fills the form in a real browser and, in **review mode**, waits for your ✅ before submitting. **Auto mode** can be switched on later, with strict gates and caps.

```mermaid
flowchart LR
    U["You on Telegram / WhatsApp"] <--> GW["Channel Gateway"]
    GW <--> OR["Orchestrator"]
    OR --> DIS["Discovery"]
    OR --> MAT["Matching"]
    OR --> PREP["App Prep"]
    OR --> APP["Applier"]
    OR <--> CON["Concierge"]
    DIS --> DB[("MongoDB Atlas")]
    MAT <--> MM["Memory Manager"]
    PREP <--> MM
    APP <--> MM
    CON <--> MM
    MM <--> DB
```

## Getting started (Phase 1)

You need: Docker Desktop, a Telegram account, a free MongoDB Atlas account, and an API key from at least one AI provider (Anthropic, OpenAI or Google Gemini).

1. **Create your bot.** In Telegram, message **@BotFather**, send `/newbot` and copy the token. Then message **@userinfobot** to get your numeric user id.
2. **Create the database.** In MongoDB Atlas, create a free cluster, add a database user, and under *Network Access* allow your current IP address. Copy the connection string (`mongodb+srv://…`).
3. **Configure.**
   ```bash
   git clone https://github.com/pRiMeXoMeGa/Job-hunt-agents.git && cd Job-hunt-agents
   cp .env.example .env          # then fill in the values
   docker compose build
   docker compose run --rm bot python -m app.tools.genkey   # paste the output into MEMORY_ENCRYPTION_KEY
   ```
   Keep a copy of `MEMORY_ENCRYPTION_KEY` somewhere safe: without it, encrypted values (salary, visa…) can't be read.
4. **Pick your AI model.** In `.env`, set `LLM_MODEL` to one model you have a key for, e.g. `LLM_MODEL=gemini/gemini-flash-latest` with `GEMINI_API_KEY`. (For per-task models, leave it empty and edit `app/llm/config.yaml`.)
5. **Check, then start.**
   ```bash
   docker compose run --rm bot python -m app.main --check   # verifies config + database
   docker compose up -d                                     # runs in the background
   docker compose logs -f bot                               # watch what it's doing
   ```
6. **Say hi.** Open your bot in Telegram and send `/start`. Send your resume, answer a few questions, then send companies like `Careem - https://careers.careem.com`.

**The bot reads jobs from Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Recruitee and Personio job boards**, including when a company's own careers page embeds one. **Other careers pages are read with a background browser and the AI** (see [10](docs/10-custom-careers-sites.md)). Workday isn't read yet.

### Running the tests

```bash
pip install -e ".[dev]" && pytest
```
The tests use stand-ins for the AI model, the database and the job sites, so they need no keys or network.

## Design documents

| # | Document | What's inside |
|---|----------|---------------|
| 01 | [System Architecture](docs/01-system-architecture.md) | Goals, layers, components, discovery and matching strategy, modes, pluggable LLMs, deployment, key decisions |
| 02 | [Data Flows](docs/02-data-flows.md) | Sequence diagrams for onboarding, discovery, matching, the missing-info loop, submission, and the application state machine |
| 03 | [Agent Specifications](docs/03-agents.md) | Contract for each agent: inputs, outputs, tools, rules, failure handling |
| 04 | [Memory Manager](docs/04-memory-manager.md) | Research summary, memory taxonomy, sensitivity tiers, write and read paths, field resolver, consolidation, API |
| 05 | [Data Model](docs/05-data-model.md) | MongoDB collections, indexes, encryption and retention |
| 06 | [Channels and Costs](docs/06-channels-and-costs.md) | Telegram vs WhatsApp vs Slack pricing, running cost estimate |
| 07 | [Security and Guardrails](docs/07-security-and-guardrails.md) | Threat model, honesty rules, human-in-the-loop points |
| 08 | [Roadmap](docs/08-roadmap.md) | Phases, exit criteria, proposed repo layout |
| 09 | [Phase 1 Notes](docs/09-phase-1-notes.md) | What was built, chat commands, improvements after the first live run, deviations, what still needs a live check |
| 10 | [Custom Careers Sites](docs/10-custom-careers-sites.md) | Phase 3 part 1: more job boards (Workable, SmartRecruiters, Recruitee, Personio), background browser, AI reading of custom careers pages |

## Proposed stack

Python 3.12 · FastAPI · LangGraph · LiteLLM (Claude / OpenAI / Gemini, per task) · MongoDB Atlas + Vector Search · Redis + Arq · Playwright (+ browser-use fallback) · Docker Compose · Langfuse

## Decisions (decided 1 Dec 2026)

| # | Topic | Decision |
|---|-------|----------|
| 1 | Channel | **Telegram first.** WhatsApp (Meta Cloud API) added in Phase 3. |
| 2 | Auto-mode gates | Match score **≥ 80**, at most **10 applications a day**, at most **2 per company per 30 days** |
| 3 | Diversity (EEO) questions | Choose **"Prefer not to say"**. Ask only if the form has no decline option. |
| 4 | Cover notes | **Only when the form asks for one** |
| 5 | Re-scan frequency | **Every 24 hours** per company |
| 6 | Hosting | **Start on your own computer** (Docker Compose, Telegram long polling, no public URL). **Later move to managed containers or Oracle Cloud Free Tier.** Built portable from day one. See [01 §5](docs/01-system-architecture.md#5-deployment-your-own-computer). |

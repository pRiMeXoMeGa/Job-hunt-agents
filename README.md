# Job Hunt Agents

A chat-controlled, multi-agent system that finds roles matching your background on the careers pages of companies you choose, and applies to them on your behalf. A dedicated **Memory Manager** learns your details and preferences so it only asks you for things it doesn't know.

> **Status: Phase 0 design, decisions recorded 1 Dec 2026.** Next: your go-ahead to start Phase 1 (foundation + Memory Manager).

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

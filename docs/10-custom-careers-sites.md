# 10 · Custom careers sites (Phase 3, part 1)

Built on 1 Dec 2026, ahead of Phase 2. The bot now reads companies whose jobs are not on Greenhouse, Lever or Ashby.

## 1. What changed for you

- Paste any careers page link, as before. If it isn't a job board the bot already reads, it reads the page itself.
- Jobs from these sites get the same matching, cards, `/maxage`, `/forgetcompany` and cost lines as before.
- Many custom sites don't show a posting date. Those cards say **"First seen today (no date on the site)"**, and the age window counts from the day the bot first saw the job. On the first scan of a site, every matching job is shown once.
- After each scan, the summary shows one line per company, e.g. `• invideo: 14 open, 3 new in last 3 days → 1 match · 2 more to read next scan`.

## 2. How a careers page is read (cheapest step first)

```mermaid
flowchart TD
    A[Careers page link] --> B{Known job board in the link?}
    B -- yes --> API[Read the board's public API]
    B -- no --> C[Download the page]
    C --> D{Looks empty / blocked?}
    D -- yes --> E[Open it in the background browser]
    D -- no --> F
    E --> F{Job board embedded in the page?}
    F -- yes --> API
    F -- no --> G{Structured job data on the page?}
    G -- yes --> H[Use it: no AI]
    G -- no --> I{Page unchanged since last scan?}
    I -- yes --> J[Reuse last list: no AI]
    I -- no --> K[AI lists the jobs and their links]
    K --> L[For each new job with a relevant title: open its page]
    L --> M{Structured job data?}
    M -- yes --> N[Use it]
    M -- no --> O[AI extracts location, work mode, salary, date]
```

1. **Job boards with public lists, no AI needed.** Added in this release: **Workable, SmartRecruiters, Recruitee, Personio**, alongside Greenhouse, Lever and Ashby. The bot also finds them when they're embedded in a company's own page, including widgets that appear only after JavaScript runs.
2. **Structured job data.** Many careers pages publish schema.org `JobPosting` data for Google Jobs. When it's there, the bot uses it directly.
3. **AI reading.** The AI receives the page text plus a numbered list of the page's links, and returns the jobs with the number of each job's link. It also follows "next page" or "view all roles" links, up to 3 pages. Then it opens each new job whose title is relevant and extracts the facts. The description itself is the page's own text, not an AI rewrite.

## 3. Cost control

| Rule | Effect |
|---|---|
| Unchanged page | The listing step is skipped (no AI call) when the page's text and links are identical to last time. |
| Title pre-check | Job pages are opened only when the title overlaps your target titles or skills. Other jobs are stored as slim records (title only). |
| Per-scan cap | `CUSTOM_SITE_MAX_NEW_JOBS` (default 15) job pages per company per scan. The rest are read on the next scan and appear as "N more to read next scan". |
| Known jobs | Already-stored jobs are never re-read. |

Rough cost with Gemini Flash: about $0.01–0.03 for a company's first scan, then close to $0 while its page doesn't change. Both AI steps appear in `/cost` as *Finding jobs on careers sites* and *Reading job pages*.

## 4. Safety and politeness

- **Untrusted pages.** Both AI prompts say the page is untrusted data. The AI can only return job fields. Every link it picks must be one of the numbered links that were really on the page: an invented link number is dropped, and the job then points at the careers page. Page text never goes through the Memory Manager (there is a test for this).
- **Never opened:** LinkedIn, Facebook, Instagram, X/Twitter, YouTube, TikTok, Glassdoor and Indeed, even if a careers page links to them.
- **robots.txt is respected.** If a site asks bots not to read its careers page, the company is reported as "couldn't read" with that reason.
- **Pacing:** at least 1 second between requests to the same site, and at most 3 listing pages plus the job-page cap per company.

## 5. Background browser

- Playwright with headless Chromium, used only when a page is empty without JavaScript, refuses plain requests (403/429/503), or shows no jobs in plain HTML.
- It starts on first use during a scan and closes when the scan ends, so it uses no memory while the bot is idle. Images, fonts and video are not downloaded.
- **Docker:** included in the image (`pip install ".[browser]"` plus `playwright install --with-deps --only-shell chromium`). The image grows by roughly 300–500 MB. `docker-compose.yml` sets `init: true` so browser processes are cleaned up.
- **Without Docker:** `pip install ".[browser]" && playwright install chromium`. `python -m app.main --check` says whether the browser is available.
- Turn it off with `BROWSER_ENABLED=false`. JavaScript-only sites then can't be read, but everything else still works.

## 6. New settings

| Setting | Default | Meaning |
|---|---|---|
| `BROWSER_ENABLED` | `true` | Use the background browser when a page needs it |
| `CUSTOM_SITE_MAX_NEW_JOBS` | `15` | Job pages read per company per scan |

New AI tasks in `app/llm/config.yaml`: `job_listing` and `job_extraction`. `LLM_MODEL` overrides them like every other task.

## 7. Code map

| File | What it does |
|---|---|
| `app/agents/discovery/custom.py` | Page fetcher (robots.txt, pacing, browser fallback), link and text helpers, schema.org parser, AI listing and detail steps |
| `app/agents/discovery/browser.py` | `PlaywrightBrowser` (lazy start, closes after scan) and `FakeBrowser` for tests |
| `app/agents/discovery/providers.py` | New parsers: Workable, SmartRecruiters, Recruitee, Personio |
| `app/agents/discovery/agent.py` | Routes custom sites through the reader; "keep" and "slim only" records; age counted from first seen when there's no date |
| `app/agents/matching/filters.py` | `title_relevant`: the loose title pre-check |
| `tests/test_custom_sites.py` | 19 tests, including a real headless-Chromium render of a local JavaScript page |

## 8. Not done yet / known limits

- **Not verified live:** none of these were tested against the real sites from here (my workspace can't reach them): invideo, Utopai, Picsart, Animaj, Vyond. Run a scan and send me the summary lines.
- **Welcome to the Jungle** (Animaj) has no public job API, so it goes through the browser and AI path.
- **Workday** is still not read. The Workday handoff comes later in Phase 3.
- **"Load more" buttons** aren't clicked. The browser scrolls to trigger lazy loading and follows real "next page" links only.
- **Slim custom jobs whose title becomes relevant later** (you change target titles) are re-read only after they leave and re-enter the page.
- Applying on custom sites is part of the generic form agent (later in Phase 3).

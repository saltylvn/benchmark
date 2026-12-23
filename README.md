# Benchmark

**An agent team for construction project managers. Every morning it checks every job, trade and PM, then drafts the follow-ups. A person approves anything before it leaves the building.**

[![CI](https://github.com/saltylvn/benchmark/actions/workflows/ci.yml/badge.svg)](https://github.com/saltylvn/benchmark/actions/workflows/ci.yml)
&nbsp;**Live demo:** [benchmark-qypb.onrender.com](https://benchmark-qypb.onrender.com) (tap **View the demo**; the free host may take ~1 minute to wake)

[![Benchmark overview: sources, TypeScript agents (Coordinator with 11 checks, supervisor team, critic), a versioned snapshot and fact guard, the Flask service with its approval queue, REST API and security, then a named PM approves before Slack, email drafts and signed webhooks; the app on iPad and iPhone; 158 tests and 300 property-test portfolios](docs/images/benchmark-linkedin.jpg)](https://benchmark-qypb.onrender.com)

<p>
  <img src="docs/images/screens/landing-phone.jpg" width="24%" alt="Landing page on a phone">
  <img src="docs/images/screens/today-phone.jpg" width="24%" alt="Today: what is blocked and what is already drafted">
  <img src="docs/images/screens/draw-request-phone.jpg" width="24%" alt="A drafted construction-loan draw request waiting for approval">
  <img src="docs/images/screens/today-phone-dark.jpg" width="24%" alt="Today in dark mode">
</p>
<p>
  <img src="docs/images/screens/ipad-today.jpg" width="37%" alt="Today on iPad: summary, metrics and what changed since yesterday">
  <img src="docs/images/screens/ipad-queue.jpg" width="37%" alt="The approval queue on iPad in two columns">
</p>
<img src="docs/images/screens/workflow-desktop.jpg" width="74%" alt="The morning workflow: schedule, Coordinator agent and its checks, drafts behind a fact guard, human approval, then Slack, email drafts and signed webhooks">
<img src="docs/images/screens/board-desktop.jpg" width="74%" alt="Where every job stands: a board by stage with status, progress and what changed since yesterday">

---

## Why it matters

**For a builder, a missed check is a direct cost.** A lapsed insurance certificate leaves the company exposed. A late draw request holds up cash. A truss order placed a week late moves the closing date. Today a PM finds these by checking every job by hand each morning, about 45 minutes a day before any follow-up is written.

Benchmark does that check before the team starts and leaves each PM a short queue of drafted follow-ups. Each one takes about a minute to review. From the demo's own Thursday morning (Summit Ridge Builders, a fictional company: 10 jobs, 4 PMs):

| 10 | 19 | 16 | $82,200 | ~4.3 h |
| :---: | :---: | :---: | :---: | :---: |
| jobs checked before the day starts | issues found across the team | follow-ups drafted, waiting for approval | construction-loan draw caught the day it was ready | of PM admin drafted that morning (estimate) |

What that means for the business:

- **Cash flow:** draw requests and invoices are drafted on the day a milestone is done. The amounts are computed by code and can never bill past the contract.
- **Risk and compliance:** lapsed sub insurance, expiring permits and missing lien waivers are flagged before they turn into a claim or a held payment.
- **Schedule and closings:** long-lead orders and closing dates are checked against the projected finish, so a slip shows up while there is still time to act.
- **Team capacity:** at the demo's rates, about **22 hours a week** for a four-PM team, or about 1,000 hours a year. This is an estimate from [`dashboard/assumptions.json`](dashboard/assumptions.json), not a measurement.
- **Control:** nothing reaches a buyer, lender or sub until a named person approves it. A language model can only reword a draft, never change a date, amount or contact.

**Status:** a working portfolio project with a live demo on fictional data. It is not yet in use at a real builder; the roadmap below covers what a pilot would need.

---

## The team workspace

<img src="docs/images/screens/workspace-desktop.jpg" width="74%" alt="The team workspace: a shared list of open items on the left, one drafted email on the right with approve, move to later, edit and hand-off controls">

Signed-in teammates share one list at `/work`. They can hand items to each other, edit a draft, leave notes, and approve. Admins choose who approves. Nobody can approve wording they haven't read: if a teammate edits a draft, the approval is refused until the new version is on screen. See [docs/TEAM.md](docs/TEAM.md).

---

## Reviewing the code? Start here

| Look at | Why |
| --- | --- |
| [Live demo](https://benchmark-qypb.onrender.com) | The product end to end: tap **View the demo**, then **Under the hood** |
| [`src/agents/coordinator.ts`](src/agents/coordinator.ts) | The morning agent: 11 checks as one pure, tested function |
| [`tests/coordinator.properties.test.ts`](tests/coordinator.properties.test.ts) | Property tests on 300 random portfolios |
| [`src/providers/guard.ts`](src/providers/guard.ts) | The guard that stops a model from changing a date, dollar amount or contact |
| [`dashboard/automation.py`](dashboard/automation.py) | Bearer-token API and HMAC-signed webhooks with retries |
| [`dashboard/app.py`](dashboard/app.py) and [SECURITY.md](SECURITY.md) | CSRF, nonce CSP, OAuth and the two locks on sending |

## The problem

A construction PM runs 6 to 10 jobs at once, whether homes, remodels or commercial work, each with an owner or buyer, often a lender, 15 to 25 trades and a hard deadline. Most of the day goes to checking things nobody else is checking: is the electrician's insurance current, were the trusses ordered in time, did the buyer pick cabinets, has the draw been requested, will we still make closing? Each miss costs real money.

## What Benchmark does

| Every morning the Coordinator agent checks | and drafts |
| --- | --- |
| Sub insurance against booked work | A Slack nudge to the sub |
| Permits and inspections | A permit extension request; who meets the inspector |
| Lien waivers before final payment | The waiver chase |
| Completed milestones | A **construction-loan draw request to the lender** (or an invoice) with the amount computed by code |
| Buyer selections due or overdue | A reminder to the buyer |
| Long-lead orders (need-by date minus lead time) | An order email to the vendor |
| Closing dates against the projected finish | A heads-up to the owner and PM |
| Crews double-booked, quotes due, late milestones | A proposed resolution |
| PM workload against capacity | A handoff proposal |

The PM gets one queue, in a clean interface built for a phone between site visits: **Approve** or **Later** on each card, a "since yesterday" diff, a two-week look-ahead, a status board and timeline, team load, an 8:00 Slack brief, and a guided tour. It is built for the field: an iOS-style bottom tab bar on iPhone, two-column layouts on iPad, and a full dashboard on desktop. It installs to the home screen.

---

## Architecture

```mermaid
flowchart LR
  subgraph Agents["TypeScript agent layer (decides)"]
    direction TB
    C[Coordinator<br/>11 checks, pure function] --> D[changes.ts<br/>diff vs yesterday]
    S[Supervisor] --> I[Intake] --> R[Researcher] --> P[Planner] --> K[Critic]
    K -- reject --> P
    K -- approve --> E[Executor<br/>drafts only] --> B[Brief writer]
    G[guard.ts<br/>fact-preserving<br/>rewrite guard]
  end
  Agents -- "npm run export:dashboard<br/>snapshot.json (schema 1, drift-tested)" --> F
  subgraph F["Python service (reads, presents, integrates)"]
    direction TB
    W[Flask app<br/>Today · Jobs · Team · Messages · Under the hood]
    A[OAuth: Google, Slack<br/>email allowlist]
    SL[Slack connector<br/>bot or webhook, audit log]
    BR[8:00 brief scheduler]
    ST[(JsonStore<br/>atomic writes)]
  end
  F --> Slack[(Slack)]
  F -- "signed webhooks" --> N8N[n8n / any receiver]
  GHA[GitHub Actions cron] -- "/api/v1 + bearer token" --> F
  F --> Users((PMs on phone,<br/>iPad, desktop))
  F -. deploy .-> Render[Render via render.yaml<br/>gunicorn, health check]
```

**Two layers on purpose.** The TypeScript agents *decide*: every date, dollar amount and conflict is computed by plain, tested code. The Python service only *reads* the snapshot the agents export and handles people and integrations: sign-in, approvals, Slack and the brief. A test fails if the committed snapshot drifts from what the agents produce, so the UI can never show a plan the agents didn't make.

### The agents

- **Coordinator** ([`src/agents/coordinator.ts`](src/agents/coordinator.ts)): a pure function of the portfolio and the date. It runs 11 checks across every job, sub and PM, returns `risks`, `drafts`, `statuses`, `workload` and a step log, and never sends anything. Every risk carries a stable `key`, so [`changes.ts`](src/agents/changes.ts) can diff two mornings into "slipped / moved forward / new".
- **Supervisor team** ([`src/orchestrator/supervisor.ts`](src/orchestrator/supervisor.ts)): a request-level workflow (Intake → Researcher → Planner → **Critic** → Executor → Brief). The Critic scores each plan against the PM's rules and sends rejected plans back, so the run includes a real reject-and-retry. Only the supervisor routes, and specialists never call each other.
- **Language models are optional and guarded.** Mock mode is the default. A live model may only restyle prose. [`guard.ts`](src/providers/guard.ts) extracts every time, dollar amount, number, ID, date, weekday, percent, phone number, name, channel and email from the draft, and rejects a rewrite that drops, changes or adds one, or grows more than 1.6×.

## Integrations and APIs

| Integration | How |
| --- | --- |
| **Slack** | Bot token (`auth.test` for status, cached 60 s; `chat.postMessage` to send) or an incoming webhook restricted to `hooks.slack.com`. Every send and preview goes to an audit log. Two locks: `SLACK_SEND_ENABLED=1` **and** a signed-in approver. Demo sessions can never post. |
| **Approve from Slack** | The brief's most urgent items follow in its thread with Approve and Later buttons. Presses arrive at a signed `/slack/actions` endpoint, are matched to a teammate by Slack email, and use the website's approval path. Off unless `SLACK_SIGNING_SECRET` is set. See [docs/TEAM.md](docs/TEAM.md#approve-from-slack). |
| **Sign in with Google / Slack** | OAuth authorization-code flow with a `state` check, userinfo for name and email, refusal of unverified emails, and an `ALLOWED_EMAILS` / `ALLOWED_EMAIL_DOMAINS` allowlist. |
| **Automation API** | `/api/v1/morning`, `/api/v1/queue`, `POST /api/v1/brief/send` (idempotent per day), and `POST /api/v1/approvals` (a named, allowlisted approver required). Bearer token, constant-time compare, off unless configured. See [docs/AUTOMATION.md](docs/AUTOMATION.md). |
| **Signed webhooks** | `approval.recorded`, `approval.undone` and `brief.sent`, sent as canonical JSON with an HMAC-SHA256 signature and timestamp (replay window), background delivery, retries with backoff on 5xx/429/network errors, and a delivery log. Demo clicks are never sent. |
| **GitHub Actions scheduler** | [`morning-brief.yml`](.github/workflows/morning-brief.yml) wakes the service and posts the 8:00 brief on weekdays, for free. Safe to retry. |
| **n8n templates** | [`integrations/n8n/`](integrations/n8n): approvals → Google Sheets (with signature verification) and a 7:55 digest → Slack. A cross-language test proves Python-signed events verify in the template's JavaScript. |
| **App JSON API** | `/api/team`, `/api/snapshot`, `/api/runs/<key>`, `/api/slack/status`, `/api/slack/audit`, and `POST /api/approve` (session plus per-session CSRF token). |
| **Scheduled brief** | `BRIEF_AT=08:00` runs a scheduler thread that posts the team brief once a day, and skips a brief that was due before startup. |
| **Deploy** | [`render.yaml`](render.yaml) Blueprint: gunicorn, one worker by design (file-backed state, single scheduler), `ProxyFix` for HTTPS behind Render, `/healthz` that checks the data loads, auto-deploy from `main`. |
| **Link previews and PWA** | Open Graph and Twitter tags with absolute URLs, a web manifest, iOS icons, and versioned asset URLs so phones never keep stale CSS. |

## Engineering highlights

- **Evaluation by invariants.** [`tests/coordinator.properties.test.ts`](tests/coordinator.properties.test.ts) runs the Coordinator on **300 seeded random portfolios**, including new-build fields, and checks rules that must always hold:
  - it only drafts, and every draft answers a risk
  - it never bills past the contract
  - draws go only to lenders
  - client emails never mention subs, insurance or lien waivers, or quote a past date
  - risk keys are unique
  - the day-over-day diff is symmetric

  The first run found two real bugs: a crash, and a client email that promised a date that had already passed.
- **Security** ([SECURITY.md](SECURITY.md)): OAuth `state`, per-session CSRF tokens (sign-out included), `__Host-` `Secure` `HttpOnly` cookies, a nonce-based CSP with no inline scripts, HSTS, COOP/CORP, `Permissions-Policy`, a 64 KB body limit, and secrets only in environment variables. Dependabot, `npm audit`, `pip-audit` and CodeQL run in CI. The git history was scanned for keys before publishing.
- **Reliability:** atomic JSON writes under a lock (a corrupt file is set aside, not fatal), a schema check on the snapshot that returns a helpful 503 instead of crashing, and JSON loads cached per file change.
- **CI:** `npm audit` and `pip-audit`, then `npm run check` (typecheck, Node tests, ruff, Python tests) on Python 3.10 and 3.12.

| | |
| --- | --- |
| **Agents** | TypeScript, Node 20, `node:test` via `tsx`, esbuild |
| **Service** | Python 3.10+, Flask 3, Jinja, gunicorn, ruff |
| **Front end** | Server-rendered HTML, plain JavaScript, design tokens for a paper-and-ink light mode and a navy dark mode, installable PWA |
| **Infra** | Render (Blueprint), GitHub Actions (CI and a scheduled brief), n8n |
| **Tests** | 347: 97 TypeScript (fixtures, property tests, the imported-jobs check, cross-language webhook signatures) and 250 Python (routes, the team workspace, spreadsheet import, Postgres, OAuth, Slack and its buttons, automation API, webhooks, scheduler, security headers, deploy) |

## Design decisions

1. **Drafts only, a named person approves.** Construction teams trust automation with buyers, lenders and subs only if nothing leaves without a person. The code has no send path for email or invoices, and Slack sends need two locks.
2. **Code computes, models phrase.** Dates, dollars and schedule logic are deterministic and tested. A model may only reword, and the guard enforces that.
3. **Contract between layers.** One versioned snapshot (`schema: 1`), a drift test, and a schema check. The Python side never re-plans: for imported jobs it runs the same TypeScript check, bundled, with today's date.
4. **Honest numbers.** Time saved comes from per-task minutes in [`dashboard/assumptions.json`](dashboard/assumptions.json) and is always labeled an estimate. The landing page shows the demo's own numbers, not invented customer counts.
5. **One worker, one small document of state.** It's the right size for a demo and a small team. It lives in a file, or in one Postgres row when `DATABASE_URL` is set, so a host that wipes its disk doesn't lose the team's work.

## Run it locally

```bash
npm install
python3 -m venv .venv && .venv/bin/pip install -r dashboard/requirements-dev.txt
source .venv/bin/activate && npm run check            # the one check command: typecheck, tests, ruff, Python tests
npm run dashboard                                     # export the snapshot, serve http://127.0.0.1:5050
npm run demo:team                                     # the morning check in the terminal
npm run preview                                       # the playable Thursday demo, http://127.0.0.1:4173
```

Configuration lives in [`.env.example`](.env.example). Deployment, Google and Slack setup are in [`docs/DEPLOY.md`](docs/DEPLOY.md).

## Repository map

```text
src/agents/        coordinator.ts (morning check), changes.ts (day-over-day diff), intake, researcher,
                   planner, critic, executor, briefWriter
src/orchestrator/  supervisor loop (the only router)
src/providers/     model.ts (mock by default), guard.ts (fact-preserving rewrite guard)
src/fixtures/      Summit Ridge Builders: 10 jobs including two new homes, plus yesterday's state
src/export/        snapshot.ts → dashboard/data/snapshot.json
dashboard/         app.py (routes, CSRF, security headers), auth.py (OAuth), slack.py, brief.py,
                   portfolio.py (view models), store.py, wsgi.py, templates/, static/
tests/             TypeScript fixture and property tests
                   workspace.py, workspace_routes.py (the team workspace at /work)
dashboard/tests/   Python tests
dashboard/automation.py  bearer-token checks, canonical JSON, HMAC signing, webhook delivery with retries
integrations/      n8n workflow templates and a signed webhook fixture
demo/              the playable Thursday demo: a static site (index.html, app.js built from web/main.ts)
docs/              DEPLOY.md, AUTOMATION.md, PLAN.md, SHOWCASE.md and the images
render.yaml        one-click deploy
```

## Roadmap

- **More places to act:** Gmail and Outlook drafts and SMS for blockers via n8n (see [docs/AUTOMATION.md](docs/AUTOMATION.md#7-more-automation-worth-adding)).
- **Calendar:** a subscribable feed of the two-week look-ahead, then two-way Google Calendar.
- **Real data in:** spreadsheet import is live ([docs/IMPORT.md](docs/IMPORT.md)); next, a Procore connector into the same `Portfolio` shape.
- **Usage numbers** (approval rate, edits before approval) to replace estimates with measurements.

## How this was built

I designed the product, the architecture and the guardrails, and directed and reviewed the work. The implementation was pair-programmed with AI coding agents (Claude Code and Cursor), as the commit history shows. That is a deliberate part of the project: shipping a tested, deployed system quickly with AI tools, while keeping humans in charge of design decisions, review and what the software is allowed to do.

## License

MIT. All people, companies, addresses and amounts in the demo are fictional.

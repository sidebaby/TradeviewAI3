# TradeView Pro 7 — API-first market research platform

A production-oriented rebuild of the original Streamlit prototype. It combines high-performance web charting, licensed-provider adapters, deterministic simulation, persistent alerts/workspaces, server-authoritative subscriptions, and governed AI research.

> **Risk notice:** This software is for research and education. It is not a broker, does not execute live trades, and does not provide personalized financial advice. Backtests and paper results are hypothetical.

## What changed

- Removed every `LAUNCH_MODE`/client-side tier bypass and every public demo credential.
- Replaced Streamlit session authentication with opaque, hashed, expiring server sessions; HTTP-only cookies; CSRF; MFA; email verification; recovery; throttling; lockouts; and session revocation.
- Replaced incorrect portfolio math with `Decimal` cash ledgers, signed positions, long market value/short liability, immutable fills, partial-lot fee allocation, and reconciliation invariants.
- Replaced continuous-exposure vector backtests with signal-event → next-bar order → fill → portfolio simulation, bracket orders, costs, funding, dividends/splits, terminal closure, and calendar-aware metrics.
- Added Postgres/Alembic schemas for users, organizations, subscriptions, usage, workspaces, alerts, paper trading, backtests, community, marketplace, and AI metering.
- Added deterministic provider adapters for Polygon, Twelve Data, and Yahoo prototype fallback, with normalization, validation, Redis caching, source/freshness disclosure, and provider health.
- Added persistent alert and paper-order workers with idempotent bar processing and delivery records.
- Added Stripe Checkout/Portal and signed, idempotent webhooks. Plans are derived only from stored provider state.
- Added governed AI JSON schemas, evidence allowlists, citation validation, prompt-safety checks, server quotas, token/cost metering, and mandatory risk language.
- Added versioned workspaces/drawings, public-idea moderation queues, and reviewed marketplace submissions.
- Added a Next.js/TypeScript/Lightweight Charts client, Docker Compose, CI, security docs, tests, and deployment gates.

## Architecture

```text
Next.js web ──HTTPS──> FastAPI API ──> Postgres
       │                    │          (source of truth)
       │                    ├────────> Redis (cache, limits)
       │                    ├────────> licensed market providers
       │                    ├────────> Stripe signed webhooks
       │                    └────────> governed OpenAI/Anthropic adapter
       │
       └── Lightweight Charts

Alert worker ──> rules/market data ──> in-app/email/Telegram/webhook
Paper worker ──> bars ──> orders/fills/ledger/positions
```

Financial rules live in `src/tradeview_pro/domain` and do not import FastAPI, SQLAlchemy, or Streamlit. HTTP, database, market data, notifications, billing, and AI are adapters around that core.

## Quick start

### Docker (recommended)

1. Copy configuration:
   ```bash
   cp .env.example .env
   ```
2. For local development, set `APP_SECRET` to a random 32+ character value and keep `APP_ENV=development`.
3. Start the stack:
   ```bash
   docker compose up --build
   ```
4. Open `http://localhost:3000`. API docs are at `http://localhost:8000/docs` in development.

No demo account is seeded. Register a real local account. In development only, the API returns the verification token so SMTP is optional.

### Native development

Requires Python 3.12+, Node 20+, Postgres 16, and Redis 7.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
alembic upgrade head
uvicorn apps.api.main:app --reload

cd apps/web
npm install
npm run dev
```

Workers:

```bash
python -m tradeview_pro.workers.alert_worker
python -m tradeview_pro.workers.paper_worker
```

## Quality commands

```bash
ruff check .
python -m pytest --cov=tradeview_pro --cov-report=term-missing
bandit -r src apps -x tests
npm --prefix apps/web run build
```

The most important tests assert equity invariants, short liabilities, partial-close fee allocation, next-bar execution, bracket gap behavior, duplicate-bar idempotency, interval-aware annualization, input validation, and alert transitions.

## Production gates

Production/staging configuration **fails at startup** unless:

- `APP_SECRET` is 32+ characters and `COOKIE_SECURE=true`.
- Postgres is used (SQLite is development/test only).
- SMTP is configured for verification/recovery.
- Stripe secret, webhook secret, and Pro/Elite price IDs exist.
- At least one commercial provider (Polygon or Twelve Data) is configured.

Before public launch, additionally complete:

1. Execute vendor/exchange market-data display and redistribution agreements.
2. Put TLS/WAF/CDN and managed secret storage in front of the services.
3. Configure managed Postgres PITR, Redis HA, object storage, Sentry/OpenTelemetry, and paging.
4. Run load, penetration, disaster-recovery, and billing reconciliation tests.
5. Have counsel review Terms, Privacy, cookies, data licenses, AI disclosures, subscriptions/taxes, and jurisdiction-specific financial promotions.
6. Configure Stripe Tax/payment methods and test every webhook lifecycle using Stripe CLI/test clocks.
7. Add provider-specific symbol master and exchange entitlement records before representing data as real time.

## Plans and enforcement

| Capability | Free | Pro | Elite |
|---|---:|---:|---:|
| Workspaces | 1 | 25 | 500 |
| Active alerts | 3 | 50 | 250 |
| AI questions/day | 5 | 200 | 2,000 |
| Backtests/day | 5 | 100 | 1,000 |
| Paper accounts | 1 | 5 | 25 |
| Webhooks / optimization | — | Yes | Yes |
| API access / larger teams | — | — | Yes |

The browser never sets its own tier. `Subscription` is updated only by verified Stripe webhooks; every API feature resolves current persisted entitlements.

## Market data

`MARKET_DATA_PROVIDERS` is ordered, e.g. `polygon,twelvedata,yfinance`. Every response includes provider, fetch timestamp, delayed/realtime flag, and license notice. Yahoo is explicitly a development/research fallback and cannot satisfy the production startup gate.

## Key API groups

- `/api/v1/auth`: register, verify, login, MFA, reset, sessions
- `/api/v1/market`: normalized bars and provider health
- `/api/v1/backtests`: event-based runs and walk-forward folds
- `/api/v1/paper`: accounts, market/limit/stop orders, portfolio state
- `/api/v1/alerts`: rules and idempotent events
- `/api/v1/workspaces`: versioned layouts, drawings, indicators
- `/api/v1/ai`: governed evidence-based research
- `/api/v1/billing`: Checkout, Customer Portal, signed webhook
- `/api/v1/community`: moderated ideas and reviewed marketplace
- `/api/v1/team`: plan-gated members and expiring verified-email invitations

## Repository map

```text
apps/api/                     FastAPI composition and routers
apps/web/                     Next.js client
src/tradeview_pro/core/       config, crypto, validation
src/tradeview_pro/domain/     trading, backtesting, entitlements
src/tradeview_pro/services/   use cases and policy
src/tradeview_pro/infrastructure/ database, providers, cache, delivery
src/tradeview_pro/workers/    background alert/order evaluation
migrations/                   Alembic history
tests/                        financial, security, API tests
docs/                         architecture, threats, market-data policy
```

## Legal and product truth

- “Paper” and “simulated” labels must remain visible wherever performance appears.
- AI output must never be marketed as guaranteed, personalized, or suitable advice.
- Do not enable a venue/provider until contractual data rights are confirmed.
- Do not add broker execution without a separate compliance, reconciliation, key-custody, and incident-response program.

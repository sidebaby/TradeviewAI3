# Builder implementation report

## Critical issues resolved

1. **Premium bypass removed:** no `LAUNCH_MODE`; plans resolve from persisted Stripe-backed subscriptions.
2. **Public credentials removed:** no users are seeded and no password appears in UI/docs.
3. **Authentication replaced:** opaque hashed sessions, HTTP-only cookies, CSRF, expiration, lockout, Redis throttling, MFA, email verification/recovery, revocation.
4. **Equity corrected:** `cash + long market value - short liability`; covered by tests.
5. **P&L reconciled:** immutable fills, entry-fee allocation, every partial exit as a closed lot, complete cash ledger, invariant checks.
6. **Backtester replaced:** event signals, next-bar fills, realistic costs, brackets, corporate actions, funding, terminal closure, correct annualization.
7. **Modules integrated:** paper, AI, alerts, billing, workspaces, social, and marketplace have API routes; web renders market/AI workflows.
8. **Alerts persisted:** durable rules/events/attempts with continuous worker and idempotency keys.

## High issues resolved

- Postgres schema + Alembic replaces production SQLite.
- Every timestamp is timezone-aware.
- Real Polygon/Twelve Data adapters and explicit Yahoo fallback replace fake provider claims.
- Redis caching, provider health, failure fallback, freshness and license metadata added.
- Stops/targets and order lifecycle are evaluated by a background worker with duplicate-bar protection.
- Stripe Checkout/Portal and signed idempotent webhooks replace direct trial upgrades.
- OpenAI/Anthropic dependencies, structured outputs, quota/cost records, evidence/citation boundaries and prompt checks added.
- Symbols are allowlisted; webhook URLs reject private networks; chart client does not export CDN-dependent HTML.
- Docker, migrations, CI, tests, README, env template, security and licensing docs added.

## Deliberate external gates

Software cannot create market-data rights, payment accounts, tax registrations, SMTP credentials, or legal approvals. Production configuration refuses to start without the critical technical credentials. The operator must complete the checklist in `README.md` and `docs/`.

# Release validation — TradeView Pro 7.0.0

Validated on 2026-07-14:

- Python formatting: passed (`ruff format --check`)
- Python lint/security rules: passed (`ruff check`)
- Python compilation: passed
- Backend tests: 18 passed
- Bandit security scan: passed; no reported issues
- Alembic initial migration: passed
- Authenticated API smoke test: passed across registration, verification, session cookie, CSRF, entitlements, paper account, analytics, workspace, alert, idea, collaboration limit, and logout
- OpenAPI generation: 33 paths
- Python wheel build: passed
- Next.js optimized production build: passed
- TypeScript validation: passed during Next.js build
- npm production audit: 0 vulnerabilities

External launch dependencies remain intentionally fail-closed: commercial market-data agreements and credentials, Stripe account/prices/webhook secret, SMTP, production Postgres/Redis, TLS/WAF, backups, observability, legal review, and operational drills.

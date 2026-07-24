# Architecture decisions

## ADR-001 — API-first modular monolith
Start with a modular monolith to preserve transactional correctness while keeping domain boundaries extractable. Split ingestion, backtest compute, and alert delivery only after measured load requires it.

## ADR-002 — Decimal ledger and immutable executions
Money and quantities use `Decimal`. Orders create immutable fills and ledger entries. Positions, P&L, and equity are projections. Reconciliation is an executable invariant, not a dashboard formula.

## ADR-003 — Opaque server sessions
Opaque random tokens are stored only as HMAC digests, sent in secure HTTP-only cookies, expire server-side, and can be revoked. CSRF uses a separate proof. This avoids long-lived self-authorizing browser JWTs.

## ADR-004 — Provider and billing boundaries
Market data and billing are adapters. Provider metadata, freshness and license notices survive normalization. Entitlements are derived from verified webhook state, never browser/session claims.

## ADR-005 — Governed AI
AI sees server-built evidence records under source IDs, returns validated JSON, and cannot add unapproved citations. Quotas and estimated cost are persisted. No API key means explicit unavailability—not fabricated analysis.

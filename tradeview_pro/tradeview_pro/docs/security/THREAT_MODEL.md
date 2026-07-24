# Security threat model

## Protected assets
Account identity, subscription entitlements, market-data credentials, AI/billing spend, private workspaces, paper portfolios, alert destinations, and audit records.

## Principal controls
- Credential stuffing: bcrypt cost 12, Redis/IP+identity throttling, lockouts, generic reset responses, optional TOTP.
- Session theft: high-entropy opaque tokens, HMAC-only database storage, HTTP-only/Secure/SameSite cookies, expiry/revocation.
- CSRF/XSS: per-session CSRF proof, strict JSON UI, no untrusted HTML rendering, security headers, frontend CSP should be finalized at edge.
- Tenant escape: every business query includes `organization_id`; membership resolves server-side. Add Postgres RLS as defense-in-depth before enterprise launch.
- SSRF: HTTPS-only webhook destinations, DNS resolution, global-address requirement, redirects disabled. Re-resolve at dispatch.
- Billing fraud: Stripe signature verification, event ID uniqueness, server-only plan mapping.
- AI injection/exfiltration: source data treated as evidence, question checks, structured schemas, citation allowlist, no secrets in prompt/logs.
- Supply chain: exact runtime lockfile plus CI lint/test/Bandit. Add Dependabot, hash pinning, image scanning, signatures, and SBOM in the release pipeline.

## Required production exercises
External penetration test, authorization matrix tests, restore drill, secret rotation drill, webhook replay test, incident tabletop, and privacy/data-retention review.

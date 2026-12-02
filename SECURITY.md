# Security Policy

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues, pull requests, or discussions.

Instead, report vulnerabilities privately through [GitHub Security Advisories](https://github.com/nmrajin/Tessuvra/security/advisories/new).

When reporting, please include as much of the following as possible:

- Description of the vulnerability and potential impact (e.g., tenant isolation, authentication/MFA, ledger/stock guard bypass, XSS/CSP, or privilege escalation)
- Affected component, endpoint, or migration/guard
- Step-by-step reproduction instructions or a minimal test case
- Suggested remediation, if any

We will acknowledge receipt promptly, investigate, and coordinate disclosure once a fix is verified.

## Security Architecture Highlights

Tessuvra enforces defense-in-depth across the application and database layers:

- **Tenant isolation:** 47 business tables with forced PostgreSQL Row-Level Security (RLS) policies and composite tenant/company foreign keys; production rejects privileged/owner database roles.
- **Financial & inventory integrity:** 49 PostgreSQL triggers and immutability/balance guards protecting posted journals, stock movements, valuations, payables, and receivables.
- **Authentication & access control:** Session-based authentication with CSRF protection, encrypted TOTP MFA, single-use recovery codes, dual-control configuration publication in production, and explicit company role grants.
- **Web hardening:** Hash-based Content Security Policy (CSP), `no-store` / `X-Frame-Options: DENY` headers, and Nginx edge rate limits.

For additional details, see [docs/ACCESS.md](docs/ACCESS.md), [docs/TENANCY.md](docs/TENANCY.md), and [docs/WEB_AUDIT.md](docs/WEB_AUDIT.md).

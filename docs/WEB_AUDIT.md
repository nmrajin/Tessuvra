# Web audit and corrections — 5 November 2026

Scope: implemented Tessuvra foundation, authentication/access/configuration, masters and purchase-requisition screens/API, production SPA output and Nginx rules. This is a source and automated-browser audit, not a penetration-test certification or production deployment acceptance.

## Findings fixed

| Finding | Correction and regression evidence |
|---|---|
| Installed Python dependencies had known advisories | DRF 3.16.1 → 3.18.3; cryptography 46.0.7 → 50.0.2; pytest 8.4.2 → 9.2.0. The initial scan reported 14 entries representing 10 distinct advisories across these three packages; duplicate advisory IDs were counted once. Rescan finds zero known advisories. Some cryptography issues affect APIs unused by this app; upgrading also updates its bundled OpenSSL. |
| Password throttles were worker-local | Database-backed per-normalized-identity HMAC buckets; five failed passwords lock authentication for five minutes, shared across workers and login attempts. Nginx adds IP rate limits. API IP throttle cache is still local; a multi-edge production installation needs shared ingress limits. |
| Session lifetime could extend with activity; logout did not notify other tabs | Eight-hour absolute and 30-minute idle limits, version checks, cross-tab sign-in/out broadcasts, cache clearing on identity changes/expiry and back-forward-cache reload. Notifications identify the originating document so the same tab does not reload itself during sign-in. Backend/browser regressions verify these. |
| Background refresh could overwrite unsaved requisition edits | Draft editors keep the version originally opened, preserve local text on refresh/stale-save conflicts and require an explicit discard/reload. Policy choices also exclude users who cannot read documents, preventing an unusable quorum. |
| Unauthorized work-reference links and an endless overview loading count | Overview links/counts now respect read grants, including requisition-only roles. |
| Missing SPA script policy/security response headers | Build hashes the exact static inline bootstrap scripts; production shell allows self and those hashes, with no script `unsafe-inline`/`unsafe-eval`. CSP blocks injected scripts. Same-origin resource restrictions, no framing, nosniff, referrer/permissions policy and no-store shell/API/admin responses are covered. Inline styles remain allowed for validated company branding and native admin styling. |
| Faint text and brand-dependent contrast | Darker muted/table/nav/status text, computed black/white foreground for brand buttons and a readable derived brand text color. axe scans login, working screens and create forms after real authentication. |
| Mobile drawer lacked a complete keyboard boundary | Dialog semantics, inert background/closed navigation, focus entry/trap, Escape/close and focus restoration. Browser checks exercise keyboard behavior. |
| Error feedback and keyboard entry needed improvement | Focusable live error notices with field messages, a skip-to-content link and named main targets. Decision textarea has an explicit accessible name. |
| Requisition lists loaded full lines and approval histories | Paginated lists now return summaries and join only requester data. Details load lines/snapshots/decisions on demand, bounding list payload independently of line count. |
| Avoidable font payload and asset caching/compression gaps | Local Latin font files, route-split production build, immutable fingerprinted assets with gzip; missing assets return 404 without immutable caching; HTML remains no-store. |
| Privileged delegated grants could avoid administrator enrollment policy | Configuration publication and requisition configuration/decisions require MFA enrollment when the production policy is enabled, including custom roles. Enrolled sessions still require factor verification. |
| Production settings/proxy inputs were too permissive | Validate Fernet keys at startup, explicit production hosts and a sufficiently long independent secret; JSON-only rendering, 1 MiB body bound, explicit trusted-proxy option and proxy-count handling. Nginx overwrites forwarded IP values. |

## Repeatable checks

The local pre-push script validates the combined OpenAPI schema and checks the five generated API contracts.

With hosted CI paused, run `bash scripts/check-local.sh` before pushing to check installed Python and npm dependencies, backend lint and migrations, generated contracts, PostgreSQL tests, frontend formatting and types, and the production bundle in Chromium. Browser results include axe findings and Lighthouse JSON. `scripts/check_edge.py` starts Nginx with the shipped rules and tests shell CSP and security headers, gzip, immutable assets and missing-asset behavior.

The initial local SQLite run passed 79 tests and skipped 12 PostgreSQL cases. See [foundation status](FOUNDATION_STATUS.md) for the current local coverage and the draft PR/MR pipelines for production-build browser and PostgreSQL results. PostgreSQL CI exercises the restricted runtime role, row-level policies and concurrent transactions.

Initial measured production login on local HTTP/Vite preview, mobile Lighthouse simulation: **Performance 92, Accessibility 100, Best practices 96**, FCP 2.08 s, LCP 2.62 s, TBT 193 ms, CLS 0.030. Performance varied from 76 to 95 across shared-workspace runs. These are laboratory observations, not user field metrics or an authenticated-workspace performance certification. The preview server is for local inspection only; Nginx is the shipped server. Later runs and raw reports are retained in CI artifacts. SEO is deliberately excluded because this is a private, noindex ERP.

The initial 96 best-practices result exposed Zod probing `new Function` under the strict policy. The app now configures its interpreter mode before schema creation, preserving CSP without permitting eval. A browser regression asserts that legitimate login and navigation produce no Chrome issues; the separate injection test still proves blocking. The corrected local rerun scored **95 performance / 100 accessibility / 100 best practices** (FCP 2.03 s, LCP 2.56 s, TBT 61 ms, CLS 0.030), with no legitimate-navigation Chrome issues; an aggregate score does not establish production acceptance.

## Deployment acceptance still needed

- Install behind HTTPS and test the real trusted proxy chain. `ERP_TRUST_PROXY=1` is allowed only when the API is unreachable except through the trusted ingress that overwrites forwarded headers. The supplied development Compose HTTP listener is not a production TLS configuration. An outer TLS terminator needs an explicitly validated ingress configuration; forwarding HTTP as HTTPS from an untrusted client is not supported.
- Run `manage.py check --deploy` using the restricted PostgreSQL runtime role after owner-run migrations and runtime grants. Set the explicit deployment mode, host/origin list, independent Django/Fernet secrets and mandatory administrator MFA. Test cookie/CSRF/redirect behavior over actual HTTPS. HSTS starts at one hour; domain-wide/preload policies require deliberate domain ownership review.
- Compose runs `run_maintenance --watch` daily (`prune_login_buckets`, `prune_account_events` with 180-day account security event retention, and Django `clearsessions`); non-Compose installations schedule `run_maintenance` daily. Wire ingress/login alerts and rehearse key recovery and database backup/restore.
- Verify password reset and invitation delivery with the live SMTP relay. Operator recovery for lost MFA, company-level authentication-event reporting, operational monitoring, supported installation upgrades and recovery acceptance remain open.

The full ERP scope is not complete. See FOUNDATION_STATUS.md and PURCHASING.md for implemented operations and the remaining modules.

## Primary guidance consulted

- [Django deployment checklist](https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/)
- [OWASP HTTP headers](https://cheatsheetseries.owasp.org/cheatsheets/HTTP_Headers_Cheat_Sheet.html)
- [W3C form notifications](https://www.w3.org/WAI/tutorials/forms/notifications/)
- [Vite preview configuration](https://vite.dev/config/preview-options.html)
- [DRF security advisories](https://github.com/encode/django-rest-framework/security/advisories)
- [cryptography changelog](https://cryptography.io/en/latest/changelog/)
- [axe Playwright API](https://github.com/dequelabs/axe-core-npm/blob/develop/packages/playwright/README.md)

- [Zod CSP/interpreter configuration](https://zod.dev/compile#content-security-policy)

The stock-control browser extension exercises transfers, issues, supplier returns, dependency-blocked reversals and mobile forms. Repeated sign-ins from the one loopback IP exposed a suite rate-budget collision. The browser server now uses an explicit development-only settings module with a 200/minute login-IP budget; normal settings retain 20/minute and the database password lockout remains active in browser tests. The browser module fails closed outside explicit development mode.

The manual-ledger increment adds a two-user preparation/posting/period-close/reversal/trial-balance browser scenario, including axe and mobile checks. Journal list aggregation is bounded to the selected page; report totals explicitly cover all account pages. Money display uses validated decimal strings. Production checks now require the accounting contract and database guards as well.

The valuation increment adds permanent-account activation through paginated lookups, dated all-page cost/control-account reconciliation, source journal/movement detail and automatic-journal correction guidance. Money remains decimal strings, source lists aggregate only the selected page, and the real-backend browser scenario includes axe scans, denied finance reads and mobile table wrapping.

Stock mutations invalidate valuation, journal, trial-balance and period caches together. Manual journal commands invalidate the valuation reconciliation as well, so returning to a recently opened report reflects the control-account change.

The 23 November checks include 390-pixel layouts for the catalog CSV action, account security and the sales order form. Chromium checks horizontal overflow and runs axe against those rendered views. Supplier aging, supplier bills and confirmed sales order detail also have axe coverage. The hosted runs also verified the dedicated HTTPS installer and PostgreSQL restore drills before CI was paused.

The email recovery browser scenario checks the request and confirmation screens with axe and follows links from a local mail outbox. The audit also covers the sign-in recovery link touch target and keyboard scrolling for the mobile master-data lists.

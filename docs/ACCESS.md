# Company access and account MFA

This increment adds company invitations, configurable action roles and authenticator MFA to the shared SaaS/standalone foundation. It does not implement hosted customer signup, subscription billing or the remaining ERP transactions.

## Roles and memberships

Company administrators have all current company actions plus access management. Catalog and partner read/maintenance grants are described in MASTER_DATA.md. A built-in member can read work references. A custom company role replaces that member default with its selected actions:

| Grant | Behavior |
|---|---|
| configuration.read | Read configuration revision history |
| configuration.draft | Save configuration drafts |
| configuration.publish | Publish a valid draft, retaining stale-base checks |
| work.read | Read historical work references, including when new creation is disabled |
| work.create | Register work when the module is enabled |
| audit.read | Read company activity |
| receivables.import_opening | Import the customer opening-balance batch and its CSV template/preview (MFA-privileged in production) |
| receivables.service_credit | Post customer service credits against an open invoice (MFA-privileged in production) |
| payables.service_credit | Post supplier service credits against an open supplier bill (MFA-privileged in production) |
| finance.export | Export trial balance, supplier/customer aging, journals, supplier documents and customer documents as CSV (with the matching read grants) |
| inventory.export | Export stock balances as CSV (with inventory.read) |
| orders.export | Export sales and purchase orders as CSV (with sales.read or purchasing.read) |

Report and document CSV exports follow master-data exports: they need their read grants plus the dedicated export grant above, and are MFA-privileged when administrator MFA is required. Built-in administrators have them automatically. Custom roles do not; administrators must add these grants to every role that should keep exporting. JSON reports and lists need only read grants.

Select configuration.read alongside configuration drafting/publication when the role needs the settings UI. Select work.read alongside work.create for the work-entry UI. An empty role grants no actions. Access management cannot be delegated through custom roles. Global identity/platform permissions remain separate.

Team & access lets company administrators create/update roles, create/revoke invitations, change a member's role and revoke company access. Lists paginate. Refresh access fetches changes made in another session. Services recheck current grants for every action; browser visibility is not authorization. Removing or demoting the last active company administrator is rejected through the supported access service, including Django admin. Platform-level suspension remains an operator responsibility.

Django admin exposes scoped checkbox role forms and existing-member updates through the same services. It never exposes the UserSecurity model or invitation token hashes. Configuration/publication/work/audit administration uses the same action grants. Users need a separately assigned staff flag to enter Django admin; invitations never grant staff or superuser privileges.

## Invitations

Create a link in **Team & access**. Share it privately or select **Email invitation** to send it to the specified teammate when SMTP is enabled. Email uses the original invitation recipient and checks that the invitation and issuer still qualify. Keep the link open until the mail server accepts the message. If delivery fails, you can share the link directly or retry after the one-minute cooldown.

The raw 256-bit token is returned when the invitation is created. Only its SHA-256 digest is stored. The token goes in a URL fragment, which keeps it out of HTTP paths, query strings and access logs. Do not add analytics or third-party scripts to invitation or security pages.

Links expire after three days, can be revoked, and can be accepted once. Acceptance verifies the token, invited email, active tenant/company and current issuer access. A revoked issuer cannot grant access through an older link. PostgreSQL company-row locks serialize acceptance, revocation and grant changes; replay/concurrency tests verify single consumption.

New users choose a validated password, then sign in. Existing users must sign in as the invited identity, including MFA when enrolled; an invitation cannot reset their password, replace an existing company grant or restore a revoked customer/company membership. Acceptance adds only an explicit company membership and, if absent, a member-level customer membership. It never grants customer-administrator status.

The acceptance service is the only capability-authorized tenant scope: it establishes the supplied ownership context internally, validates the capability before any grant, and restores context on exit. Normal API/admin/jobs still require tenant_scope(actor, tenant_id). Standalone acceptance rejects invitations belonging to any other account.

## Authenticator MFA

Account security is available independently of company selection. Enter the current password, add a time-based account to an authenticator using the setup key, then confirm a six-digit code. Setup expires in ten minutes. Enrollment returns ten random recovery codes once; store them privately before leaving the page. Each recovery code works once.

PyOTP implements TOTP; secrets are encrypted using cryptography's MultiFernet. Recovery codes use Django password hashing. PostgreSQL locks the identity's security row while consuming a code. The last accepted time counter rejects replay, with a one-step clock tolerance. Five failed attempts lock factor verification for five minutes across sessions/workers. Starting a fresh login/setup does not clear account-wide failures.

Password authentication for an enrolled identity creates a five-minute pending challenge, not an authenticated ERP/admin session. Factor completion rechecks active identity and the password-derived session hash, rotates the session and records the security version. Enrollment/disable increment that version: older sessions lose access on their next request. Native /admin/login/ routes to the same MFA-aware sign-in screen. Disabling needs the current password and an unused factor/recovery code.

Signed-in users can change their own password in Account security, including through the Django admin password-change link. The form requires the current password and confirms the new password. Enrolled accounts also need a fresh authenticator code. Changing the password rotates the current session identifier, keeps its expiration and invalidates other sessions and pending sign-ins. Existing MFA enrollment and recovery codes remain valid.

ERP_REQUIRE_ADMIN_MFA defaults to **1 outside DEBUG**, **0 in development**. With this policy enabled, company administrators must enroll before company API access, and staff must enroll before Django admin. Disabling a factor does not bypass that enrollment requirement. Production operators must retain this policy during deployment. Normal standalone ERP operations use the same authentication and require no hosted billing call.

## Account security events

Each person has a personal security history. It is global to the identity (no customer or company ownership), so it follows the account across customers and works without a tenant context. Only an existing account gets rows: a sign-in attempt for an unknown email records nothing and returns the same response as a wrong password.

Recorded kinds: `login_succeeded` (after the full sign-in, including MFA when enrolled), `login_failed` (wrong password for an existing account, including the failure that starts a lockout; attempts rejected while locked are not recorded, which bounds rows per lockout), `mfa_failed` (wrong code at the sign-in verification step, up to and including the failure that locks the factor; attempts rejected during the lockout are not recorded), `recovery_code_used`, `logout`, `password_changed`, `password_reset_completed`, `mfa_enabled`, `mfa_disabled` and `invitation_accepted`. Each row holds only the kind, time, client IP address and a truncated (300 character) user agent. Passwords, tokens, codes, secrets and email addresses are never stored. The IP address uses the same derivation as API throttling and follows `ERP_TRUST_PROXY`; it is empty when unavailable. Recording happens in the identity services (API and admin paths share it) inside a savepoint, so a recording failure is logged and never changes the sign-in outcome.

`GET /api/v1/auth/security/events/` returns the signed-in person's own events, newest first, paginated like other lists (`kind`, `occurred_at`, `ip_address`, `user_agent`). It has no filters and no way to read another user's rows. Django admin shows a read-only list (filter by kind, search by user email) to platform superusers only; nobody can add, change or delete rows there. Deleting a user removes that user's events.

Events are kept for 180 days. The Compose `maintenance` service runs `run_maintenance --watch` daily (`prune_login_buckets`, `prune_account_events` and `clearsessions`); non-Compose installations schedule `uv run --no-dev python manage.py run_maintenance` daily. Migration 0008 adds the `foundation_accountevent` table. The runtime role needs read/write access to it: `scripts/standalone-role.sh` already grants all current and future public tables, and installations with hand-managed grants must grant SELECT, INSERT, UPDATE and DELETE on that table. It is not row-level-secured, so the forty-eight protected tables and fifty-one guards are unchanged. Company-administrator reporting of members' authentication events remains open pending a privacy decision.

## Email password reset

Select **Forgot your password?** on the sign-in page when email delivery is configured. The same confirmation appears for eligible and ineligible addresses. Every syntactically valid address follows the same queueing path, and an address has a three-minute cooldown. The worker checks for an active account with a usable password before sending. A dedicated installation also checks for active membership in its pinned customer.

Reset links expire after 30 minutes and are single use. Resetting signs the user out of existing sessions and invalidates pending sign-ins. Existing MFA enrollment and recovery codes stay active, and the user signs in again with the new password and their factor when required. Lost authenticator access still requires a saved recovery code or operator support.

## Email configuration

Set `ERP_PUBLIC_ORIGIN` to the URL customers actually use, including a nonstandard port if applicable. Use HTTPS in production. Set `ERP_EMAIL_HOST`, `ERP_EMAIL_FROM` and any SMTP credentials in `ERP_EMAIL_USER` and `ERP_EMAIL_PASSWORD`. Select STARTTLS with `ERP_EMAIL_SECURITY=tls` (default port 587) or implicit TLS with `ssl` (default port 465). Override the port with `ERP_EMAIL_PORT` if the mail provider requires it.

Apply foundation migration 0007 and grant the restricted runtime role read/write access to the new queue table and its sequence. Run `uv run --no-dev python manage.py deliver_password_resets --watch` alongside the application with the same environment and restricted database connection. For Compose, enable the `email` profile with the usual project, environment and file flags. For the development Compose file, apply migrations before starting the worker. The command without `--watch` drains up to 50 due requests and exits.

The queue stores encrypted addresses temporarily and keeps no reset tokens. The worker makes up to three attempts, drops requests after their delivery window and logs failed sends without recipient addresses or tokens. Monitor the worker and confirm real inbox delivery for both flows when provisioning SMTP. The Compose `maintenance` service runs `run_maintenance --watch` daily (`prune_login_buckets` for inactive login and email cooldown records, `prune_account_events` for the 180-day account event retention, and `clearsessions`); non-Compose installations schedule `run_maintenance` daily.

## Encryption and deployment

Production startup requires ERP_MFA_ENCRYPTION_KEYS: a comma-separated list of independent Fernet keys, newest first. Generate and store keys through the deployment's secret manager; a local generation command is:

```bash
uv run python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

Keep keys separate from database backups and DJANGO_SECRET_KEY, and protect their own backups. Development alone can derive an explicit development key from the Django secret. Production has no derived-key fallback. MultiFernet decrypts with the supplied older keys and encrypts new secrets with the first. Removing an old key requires a separately rehearsed re-encryption migration; configuring a new first key alone does not rewrite stored credentials.

Apply migration 0004 using the owner/migration connection, grant runtime access to its new tables, then run deployment checks with the restricted runtime connection. CompanyRole and Invitation have forced tenant policies and composite company/tenant/role/issuer foreign keys. These seven access/foundation tables and three shared-master tables are part of the current runtime requirement of forty-eight protected tables and fifty-one enabled financial, stock and sales guards; see TENANCY.md. This includes purchasing, stock and accounting records; historical migration stages are listed in TENANCY.md. UserSecurity is identity control-plane data with explicit own-user service access, rather than business-table RLS.

For initial provisioning, first create an active platform superuser, Tenant and the operator's TenantMembership in Django admin (after MFA enrollment). Create the initial administrator identity using operator tooling, then run:

```bash
uv run python manage.py provision_company \
  --tenant CUSTOMER_UUID --operator-email operator@example.com \
  --admin-email administrator@example.com --name 'Example company' --slug example
```

This command requires an active superuser with customer access, creates a new company and first administrator atomically, and refuses to revive a disabled customer membership. The assigned administrator drafts initial configuration and invites a second authorized reviewer before publishing. The reviewer needs configuration read and publish grants and must satisfy the deployment’s MFA policy. CLI provisioning is privileged operator work, not a password/MFA recovery bypass exposed to customers.

## Remaining release work

Production SMTP delivery acceptance, customer-account signup, operator recovery for lost MFA, passkeys, company-level authentication-event reporting and shared multi-edge IP throttling remain open. Password lockouts and MFA failure/replay controls are database-backed across workers. Existing API IP throttle caches remain process-local; Nginx adds per-edge IP limits. Sessions have eight-hour absolute and 30-minute idle expiry. Delegated configuration publishers and requisition approvers/configurators, purchase-order issuers and receipt-reversal operators, stock transfer/issue/return operators and stock-reversal operators and finance configurators/account/period maintainers/posters/reversers also need enrollment when the production MFA policy is enabled. Clock synchronization, TLS/proxy validation, secret rotation/recovery and support procedures still need production acceptance. This milestone does not establish a production-ready authentication service or complete ERP release.

Implementation references: [PyOTP](https://pyauth.github.io/pyotp/), [cryptography Fernet](https://cryptography.io/en/latest/fernet/), [Django authentication](https://docs.djangoproject.com/en/5.2/topics/auth/default/), [OWASP password reset guidance](https://cheatsheetseries.owasp.org/cheatsheets/Forgot_Password_Cheat_Sheet.html).

Production requires a different authorized user to publish every configuration draft, including the first. Both workspace and Django admin use the same publication service. Reviewers can browse earlier drafts and see the preparer. Keep at least two authorized people available for operational configuration changes. To exercise this separation in development, set ERP_REQUIRE_CONFIG_REVIEW=1 after seeding demo companies.

Account security can replace recovery codes after password and fresh authenticator verification. Replacement invalidates old codes and other sessions while preserving the current session expiry. New codes are returned once in a no-store response.

# Dedicated installation

The standalone Compose stack runs an HTTPS web edge, a private API, and a dedicated PostgreSQL database. Migration and database-grant jobs finish before API startup. The running API uses a restricted user and fails startup if migrations, tenant policies or guards are missing. Normal ERP operations use the dedicated database and require no hosted billing account.

1. Check out the intended release revision and copy `.env.standalone.example` to `.env.standalone` with permissions `0600`. Set the customer UUID, hostname and certificate chain/key files. Generate independent migration and runtime passwords, the Django application key and the Fernet MFA keys. Save a protected copy of the application and MFA keys for recovery. Use a separate Compose project name for each installation and tag both application images with the release revision.
2. Validate and start the installation.

   ```sh
   docker compose -p tessuvra-customer --env-file .env.standalone -f compose.standalone.yaml config --quiet
   docker compose -p tessuvra-customer --env-file .env.standalone -f compose.standalone.yaml up -d --build --wait
   ```

3. Use `docker compose exec api` with the same project, environment and file flags to run `uv run --no-dev python manage.py createsuperuser`. Bootstrap the customer with `uv run --no-dev python manage.py bootstrap_standalone --name "Customer name" --slug customer --operator-email operator@example.com`. The command uses the UUID from configuration and refuses to replace an existing customer's access. Create the initial company with `provision_company` as described in [access setup](ACCESS.md).
4. Sign in through HTTPS, enroll MFA and invite a separate configuration reviewer. Publish the initial company settings with that reviewer before enabling business modules. Confirm `/ready/`, the certificate chain and the first authorized workspace workflow from a client network before onboarding real data.

For invitation email and password reset, configure SMTP and the public HTTPS origin in the standalone environment file. Add `--profile email` before `up` when starting the dedicated installation. The email worker uses the same restricted runtime database role. See [email setup](ACCESS.md#email-configuration).

The `maintenance` service runs `run_maintenance --watch` daily with the restricted runtime role to remove inactive login records, old account events and expired sessions. It needs no profile or email settings.

The migration password is used exclusively by PostgreSQL initialization and the two migration/grant jobs. The runtime user receives table access and sequence usage, plus read access to migration history. Keep PostgreSQL and the API off public host ports. Terminate TLS at the included edge or handle a custom reverse proxy as a separate reviewed deployment. The included edge accepts HTTPS directly.

For planned upgrades, stop application traffic, take a restorable database backup, build the target revision under a new image tag, and start the stack with the same project and volumes. Check readiness and the critical workflows again. Keep the old images and data archive available. Rehearse rollback with a separate recovery environment before serving traffic from an older revision. See [database recovery](RECOVERY.md).

The CI smoke test builds the production images, starts the dedicated stack against PostgreSQL, validates HTTPS with a test CA certificate, checks readiness and provisions a test company. Customer DNS/certificates, scheduled backups, alert destinations, offline installation media, licensing and live upgrade acceptance remain installation work.

# Security Policy

## Supported versions

Security fixes are applied to the current release line. At the time of the `v1.0.0` release, that is `1.0.x`.

## Reporting a vulnerability

Please do not open a public issue for a suspected vulnerability. Use the repository's **Security → Report a vulnerability** flow (GitHub Security Advisories) so the report and any proof of concept remain private.

Include:

- the affected version or commit;
- a description of the impact and the deployment assumptions;
- reproduction steps or a minimal proof of concept;
- whether the issue is already public.

You can expect an acknowledgement within three business days and a status update within ten business days. Please allow time for a fix and coordinated disclosure before publishing details.

## Scope

In scope:

- authentication, authorization, tenant isolation, API key handling;
- request validation, SSRF, injection, unsafe deserialization, path traversal;
- secrets exposure in logs, errors, images, or repository files;
- rate-limit, budget, idempotency, cache, queue, and circuit-breaker bypasses;
- dependency and container configuration issues.

Out of scope for this project:

- prompt injection or model output quality as a standalone issue (the gateway is a data plane, not a prompt firewall);
- denial of service that requires unlimited valid admin/chaos credentials;
- findings that require enabling the test-only chaos control plane on an untrusted network.

## Security model

- Client API keys have the form `shg_live_<8 hex>_<secret>`. The prefix is indexed; the full key is stored only as a SHA-256 hash and compared with `secrets.compare_digest`.
- Admin and chaos credentials are separate from client keys and compared in constant time. Chaos is disabled by default and requires `SHG_CHAOS_API_KEY` when enabled in production.
- Tenant ownership is checked for request lookup, deferred jobs, and cache entries. The cache key includes the tenant ID.
- Request bodies are capped at 256 KiB. Unknown JSON fields are rejected. Security headers are set on responses.
- Provider credentials are read from environment variables. `.env` is gitignored; `.env.example` contains placeholders only.
- The dashboard keeps the admin key in `sessionStorage` for the current browser session. It is not an SSO or RBAC system.

## Deployment hardening

Before exposing a deployment:

1. Set unique, high-entropy values for `SHG_ADMIN_API_KEY`, `SHG_CHAOS_API_KEY`, `POSTGRES_PASSWORD`, and `GRAFANA_ADMIN_PASSWORD`.
2. Terminate TLS at a trusted proxy and forward only the headers the gateway is configured to trust.
3. Keep PostgreSQL and Redis on a private network. Enable Redis authentication and persistence; back up PostgreSQL.
4. Disable chaos in production (`SHG_CHAOS_ENABLED=false`) unless you are actively running a controlled drill.
5. Restrict `/api/admin`, `/internal/chaos`, `/metrics`, and `/docs` to trusted networks or an identity-aware proxy. The Compose reference binds the backend, Prometheus, and Grafana host ports to loopback and does not proxy `/metrics` through nginx.
6. Rotate keys by inserting a replacement and setting `revoked_at` on the old key; do not reuse key material.
7. Pin container images by digest and scan them in your supply chain.
8. Review the known limitations in the README; prompt policy and per-user RBAC are not provided.

## Dependency and image handling

Python dependencies are pinned in `backend/pyproject.toml`; frontend dependencies are locked by `frontend/package-lock.json`. CI installs from those files. Dependabot or an equivalent update process should be enabled on the hosting repository.

The backend image runs as an unprivileged user. The frontend image serves static files through nginx and proxies API traffic to the backend service on the Compose network.

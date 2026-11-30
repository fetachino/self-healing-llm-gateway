# Opt-in live commercial-provider smoke test

The repository has two kinds of provider evidence:

1. **Mock/chaos tests** run in pull-request CI against deterministic mock
   deployments. They prove gateway routing, retries, breakers, billing shape,
   and OpenAI compatibility without a paid provider call.
2. **Live smoke** is an opt-in HTTP test through the running gateway against a
   real LiteLLM provider. It is never part of pull-request CI and is never run
   with a credential committed to the repository.

A mocked test is never reported as a live pass. If no credential is available,
the only honest outcome is **BLOCKED/NOT RUN**; the script's machine status for
that case is `SKIPPED`.

## Prerequisites

- A running Compose stack with the gateway at `SHG_GATEWAY_URL`.
- A bootstrap client key (`SHG_API_KEY`) and the admin key
  (`SHG_ADMIN_API_KEY`).
- One of `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` or `GEMINI_API_KEY` available
  to the **gateway backend process**, not merely the shell running the script.
- The corresponding provider row exists. The seeded LiteLLM rows are disabled
  by default; the script temporarily enables exactly one.

## Run

```bash
SHG_LIVE_PROVIDER_SMOKE=1 \
SHG_GATEWAY_URL=http://localhost:8000 \
SHG_ADMIN_API_KEY=... \
SHG_API_KEY=... \
OPENAI_API_KEY=... \
python scripts/live_provider_smoke.py
```

Optional settings:

| Variable | Default | Meaning |
| --- | --- | --- |
| `SHG_LIVE_PROVIDER` | first credentialed | `openai`, `anthropic` or `gemini` |
| `SHG_LIVE_STREAM` | `0` | Also exercise SSE streaming |
| `SHG_LIVE_MAX_TOKENS` | `16` (cap 64) | Bounded completion size |
| `SHG_LIVE_COST_BUDGET_USD` | `0.05` | Maximum billable cost the smoke accepts; it fails if the response reports more. This is not a provider-side hard cap, and `SHG_LIVE_MAX_TOKENS` bounds the call |

## What it checks

- The gateway, not the provider SDK directly, receives the request.
- A temporary class preferring only the selected provider is created through
  the admin API.
- The provider is temporarily enabled through
  `PATCH /api/admin/providers/{name}`; the response contains the enabled flag
  and the audit path is exercised.
- The OpenAI-compatible response has one choice, a message, the selected
  provider/model and gateway routing metadata.
- Usage fields are present and internally consistent.
- Cost is present with a known provenance and a positive amount; a
  provider-reported cost is not required.
- `X-Request-Id`, provider, cost and cost-source headers are present and the
  header cost agrees with the body's billable values.
- An unauthenticated client request returns the normalized `401` envelope.
- With `SHG_LIVE_STREAM=1`, SSE chunks parse, end with `[DONE]`, include one
  completion, and the final chunk carries usage plus gateway cost metadata.
  Streaming validates the body because provider-specific headers are not known
  when the HTTP response starts.
- The original provider enabled state is restored and the uniquely named
  temporary class is deleted even on failure. No credential is printed or
  written.

## Outcomes

| Outcome | Meaning |
| --- | --- |
| `SKIPPED` | Opt-in flag absent, no credential, or an unknown requested provider. Exit 0. |
| `LIVE PASS` | The gateway returned a real completion from the selected provider and all assertions passed. Exit 0. |
| `FAILED` | A real provider call was attempted and failed an assertion. Exit 1. |

The script prints a machine-readable line plus a human summary. It never says
"live pass" for a mock or for a skipped call.

## GitHub Actions

`.github/workflows/live-provider-smoke.yml` is `workflow_dispatch` only. It
starts the Compose stack, waits for `/readyz`, runs the script with repository
secrets, and tears the stack down. It is not triggered by pushes or pull
requests. An operator must configure the provider secret and explicitly start
the workflow.


## Adapter coverage in v1.5.1

The live smoke is blocked, but the provider adapter is still exercised without
network credentials by wire-level tests against a local HTTP upstream. These
tests are not a substitute for a live call; they prove how the adapter
normalizes and classifies responses.

| Behaviour | Test | Covered |
| --- | --- | --- |
| Success, usage, bearer key and request shape | test_litellm_success_parses_usage_and_sends_bearer_key | yes |
| Authentication failure is non-retryable | test_litellm_authentication_failure_is_not_retryable | yes |
| Rate limit is retryable | test_litellm_rate_limit_is_retryable | yes |
| Server error is retryable | test_litellm_server_error_is_retryable | yes |
| Malformed success body is normalized | test_litellm_malformed_success_body_is_normalized | yes |
| Timeout classification | test_litellm_timeout_is_classified | yes |
| Connection outage normalization | test_litellm_connection_outage_is_normalized | yes |
| Missing credentials fail before network | test_litellm_missing_credentials_fail_before_network | yes |
| OpenAI cached tokens and provider-reported cost | test_usage_extracts_openai_cached_tokens_and_reported_cost | yes |
| Anthropic cache-read fallback | test_usage_falls_back_to_anthropic_cache_read_counter | yes |
| LiteLLM hidden response_cost preference | test_to_result_prefers_litellm_hidden_response_cost | yes |

The OpenAI path has the most complete wire-level coverage. Anthropic and Gemini
share the LiteLLM adapter and usage normalizer, but this release does not have a
wire-level Anthropic Messages or Gemini generateContent request-shape test, and
there is no live call. Their live authentication, timeout, rate-limit,
server-error, malformed-response, retry and invoice-level cost behaviour is
therefore **BLOCKED BY EXTERNAL PREREQUISITE**, not verified.

### Cost provenance

The normalizer distinguishes three cases:

- provider_reported: the provider response (or LiteLLM's hidden response_cost)
  supplied a positive amount;
- gateway_estimate: the gateway multiplied normalized tokens by the configured
  pricing table, version 2026-12-01;
- unavailable: no trustworthy price exists.

A live smoke accepts any of the three but requires a known provenance and a
positive billable value. It never presents a gateway estimate as an invoice
amount. No live invoice comparison is possible without credentials, so
invoice-level accuracy remains blocked.

### Preflight spend bound

scripts/live_provider_smoke.py now rejects the request before any network call
if the budget is non-positive, above the $0.10 hard ceiling, or below the
worst-case estimate. The worst case uses 512 prompt tokens at $10/M and the
configured max-token cap at $30/M, so an operator cannot accidentally run an
unbounded call by setting a large SHG_LIVE_COST_BUDGET_USD or max-token value.
The per-request limit is intentionally small; this is a smoke test, not a load
test.

### Credential preflight in this release

Checked as booleans only; no value was printed or written:

    OPENAI_API_KEY=False
    ANTHROPIC_API_KEY=False
    GEMINI_API_KEY=False

Outcome: **BLOCKED BY EXTERNAL PREREQUISITE**. To unblock, inject a funded key
into the backend environment and repository secret, then run the manual
workflow. Do not paste a key into chat, an evidence file or a commit.

## This release

No provider credential was available in this environment, so the recorded
outcome is **BLOCKED/NOT RUN** (script status `SKIPPED`). Without the explicit
opt-in flag the script exits before any provider preflight:

```text
skipped: set SHG_LIVE_PROVIDER_SMOKE=1 to allow real, billable provider calls
```

With the opt-in flag but no key, its credential preflight would likewise return
`skipped: no OPENAI_API_KEY, ANTHROPIC_API_KEY or GEMINI_API_KEY is set`. The
credential booleans above were checked separately without printing values.

No live model name, token count, latency or cost is claimed. The three provider
configurations and mocked adapter tests are not a live pass. To unblock, add the
credential to the backend environment and repository secrets, then run the
manual workflow; it starts PostgreSQL/Redis/backend, registers and enables one
provider, waits for `/readyz`, and makes one bounded real call.
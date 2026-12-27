# Manifest as a routing-only layer for local model servers: research report (2026-12-18)

> Research report from the design session of 2026-12-18, written by a research agent from documentation and source reading. Nothing in it was run against a live system unless it says so. File paths without a link are in the ModelHarbor repository.

## Identification

The identification is right, with one rename. `github.com/mnfst/manifest` now redirects to **`mnfst/llm-gateway`** ("Open Source LLM Gateway"), and the product calls itself "Manifest LLM Gateway"; the site is still manifest.build. The repository was created in 2022 for an earlier, unrelated Manifest product (a backend framework), so older search results describe something else.

Sources: the GitHub API for `repos/mnfst/manifest` (returns `full_name: mnfst/llm-gateway`), https://github.com/mnfst/llm-gateway, https://manifest.build/llms.txt.

Method: I read the docs pages and a shallow clone of `main` at commit `398166cd` (2026-12-18). Paths below are relative to `packages/backend/src/` in that repo unless stated. Nothing was run against a live Manifest instance, so behaviour is as written in the source and docs, not as observed.

## 1. Adding local and custom providers

- **Dashboard**: Providers → Usage-based → "Add custom provider". Fields are base URL, protocol (OpenAI `/v1/chat/completions` or Anthropic `/v1/messages`) and an optional API key. Self-hosted mode accepts private addresses and plain `http://`. Source: https://manifest.build/docs/providers/custom-providers.md
- **Built-in local tiles**: Ollama (`OLLAMA_HOST`, default `http://host.docker.internal:11434`), LM Studio (port 1234) and llama.cpp (port 8080). The llama.cpp and LM Studio tiles are stored as custom providers (`custom:<uuid>`), so several `llama-server` ports means several custom providers. Sources: the README, `docker/docker-compose.yml`, `playground/playground.service.ts:389`.
- **HTTP admin API exists** but is not in the public docs; the dashboard, CLI and MCP server all use it. From `routing/custom-provider/custom-provider.controller.ts`:
  - `GET /api/v1/providers/custom-providers`
  - `POST /api/v1/providers/custom-providers/probe`
  - `PUT /api/v1/providers/custom-providers/:id`
  - `DELETE /api/v1/providers/custom-providers/:id`
  - `GET | POST /api/v1/routing/:agentName/custom-providers`
  - `POST /api/v1/routing/:agentName/custom-providers/probe`
  - `PUT | DELETE /api/v1/routing/:agentName/custom-providers/:id`
- **Create/update body** (`routing/dto/custom-provider.dto.ts`): `name`, `alias`, `base_url`, `api_kind` (`openai` or `anthropic`), `apiKey`, and `models[]` (1 to 500 entries) with `model_name`, optional prices, `context_window`, `runtime_context_window`.
- **Other admin routes** (controller decorators in `routing/`):
  - Tiers: `PUT /api/v1/routing/:agentName/tiers/:tier` and `.../tiers/:tier/fallbacks`.
  - Header tiers: `POST /api/v1/routing/:agentName/header-tiers`, `PUT .../header-tiers/:id`.
  - Per-key provider toggles: `GET /api/v1/agents/:agentName/enabled-providers`, `PUT | DELETE .../:tenantProviderId`.
  - Model refresh: `POST /api/v1/routing/:agentName/providers/:provider/refresh-models`, `POST /api/v1/routing/ollama/sync` (prefix inferred from the controller, not traced).
- **Admin auth**: an `X-API-Key` header carrying a management credential stored in the database, or a browser session (`common/guards/api-key.guard.ts`).
  - Credentials minted by `mnfst login` slide 30 days (`CLI_TOKEN_TTL_DAYS`) with a 90-day absolute ceiling (`CLI_TOKEN_ABSOLUTE_TTL_DAYS`).
  - The env `API_KEY` fallback authenticates but sets no tenant context, and the custom-provider routes require one. **Unverified** whether the env key can drive them; it looks like it cannot.
  - **Unverified**: how to mint a non-expiring credential for a headless service.
- **CLI**: `mnfst provider custom add --name --endpoint --api --credential-env`, plus `list` and `remove` (`packages/cli/src/commands/custom-provider.ts`). `add` probes, then creates. npm package `mnfst-gateway-cli`.
- **MCP server** at `api/v1/mcp`, with tools including `manifest_provider_custom_add`, `manifest_provider_custom_remove`, `manifest_provider_custom_list`, `manifest_agent_provider_enable`, `manifest_agent_provider_disable`, `manifest_routing_fallbacks_set` (`mcp/tools/*.tools.ts`).
- **Database**: PostgreSQL via TypeORM. Entities include `custom_providers` (models as a JSON column), `tenant_providers`, `agent_enabled_providers`, `tier_assignments`, `header_tiers`. Stored keys are encrypted with `MANIFEST_ENCRYPTION_KEY` and routing is cached in memory, so writing the database directly is the wrong integration point; use the API.

## 2. How a request is routed

Source for this section: https://manifest.build/llm-gateway/docs/llm-gateway, plus `routing/proxy/openai-model-id.ts`.

- **Explicit model names are honoured.** A `model` of the form `provider/model` goes straight to that provider, with no tier lookup; the response carries `X-Manifest-Tier: direct`.
- **Custom provider models are published as `<alias>/<model_name>`** in `/v1/models` (`shared/src/custom-provider-alias.ts`, issue #2829 closed). A bare name also resolves when exactly one discovered model has it.
- **Direct requests get no fallback** (docs: "There is no tier lookup and no fallback").
- **`auto`** resolves to the key's default tier: one model plus up to 5 fallbacks.
- **Custom tiers match on a request header**, not on the model name, for example `x-manifest-tier: batch`. A matching header wins even when the body names a model.
- **Model-ID-based tier selection is an open request** (issue #2091, open since 2026-06-02); users there run a shim that copies the body model into a header.
- **Fallback triggers**: any upstream status of 400 or above, or a pinned model leaving the model list. Exhaustion returns M101 with the primary's real status.
- **Ways to get stable workload names** such as `coding-default`:
  - Set the custom provider's alias and `model_name` so the published ID is the workload name, for example `local/coding-default`. The upstream server must then accept that model name (for `llama-server`, its `--alias`). I did not trace exactly what model string is forwarded upstream.
  - One Manifest key per workload, with the client sending `auto`.
  - A header tier, if the client can send custom headers.

## 3. Model discovery, upstream down, cold starts

- **Custom providers are never re-polled.** `GET /v1/models` on the upstream is called only by the probe step (5 s timeout, `PROBE_TIMEOUT_MS` in `custom-provider.service.ts`). The result is stored as a static list on the `custom_providers` row; the source comment says the models are "entered by hand" and the discovery cache "is never filled" (`model-discovery/model-discovery.service.ts:489`).
- **No health check or loaded-state awareness.** A listed model that is not loaded, or an upstream that is down, is only found out when a request fails.
- **Per-key model list** is cached for 2 minutes (`MODELS_CACHE_TTL_MS = 120_000`).
- **Failure handling**:
  - On a tier: an upstream error triggers Autofix (one repaired resend), then the fallback chain.
  - On a direct model ID: the error is returned to the client.
  - An unknown or disabled model returns M302 "Model not available for this key".
- **Timeouts** (`routing/proxy/provider-client.ts`, `stream-warmup.ts`, `stream-writer.ts`, `docker/docker-compose.yml`):

| Setting | Default | What it bounds |
|---|---|---|
| `PROVIDER_TIMEOUT_MS` | 180 s | Each attempt; a hang becomes a synthetic 504 |
| `STREAM_WARMUP_MS` | 15 s | First chunk after a streaming 200; otherwise "Stream warmup failed" and fallback |
| `STREAM_IDLE_TIMEOUT_MS` | 180 s | Gap between stream chunks |

- **Cold starts are a known pain point.** Issue #2094 ("Stream warmup failed: No data within 15000ms with local llama.cpp host") was closed by making the warm-up configurable (#2214). A model load longer than these values needs all three raised.
- **Streaming**: SSE is passed through after the first chunk is peeked and replayed. Full request and response bodies are also recorded to disk or S3 ("full body logs", README).
- **Limits per backend process**: `MANIFEST_CONCURRENCY_MAX` defaults to 10 concurrent in-flight requests per tenant, and `MANIFEST_RATE_MAX_REQUESTS` to 200 per minute.

## 4. Endpoints

- **Present**: `GET /v1/models`, `POST /v1/chat/completions`, `POST /v1/responses`, `POST /v1/messages` (`routing/proxy/proxy.controller.ts`). There is format conversion between OpenAI, Anthropic, Google and Responses.
- **Absent**: embeddings, rerank, legacy `/v1/completions`, audio, images. There are no such routes in the proxy controller and no issue asking for embeddings turned up. This is the largest functional gap against llama-swap, which proxies those paths.
- **Tool calling and vision**: handled in the adapters (`responses-tools.ts`, `function-tools.ts`, `inline-image-redaction.ts`). For an OpenAI-format custom provider the body appears to be forwarded as is; **not traced end to end**.

## 5. Hooks, webhooks, wake on demand

None found. `routing/proxy/provider-hooks.ts` is an internal lookup table for provider endpoints and headers, not a user extension point. There is no pre-forward webhook, plugin system or wake feature. Autofix repairs and resends failed requests but calls no external service (**wrong for 6.31.1**, seen on 2026-12-27: it sends the request to a service of the maker, see [design.md](../design.md), "What the LLM gateway does with Berth's answers"). Notifications cover spend limits only.

## 6. Auth and multi-tenant

- **One `mnfst_` key per "agent"** (the dashboard calls them Keys), sent as `Authorization: Bearer`. Keys carry tags (`project=...`) with per-tag budgets (`packages/cli/README.md`).
- **Per-key restriction is at provider level, not model level.** Each key has a set of enabled provider connections (`agent_enabled_providers`), and `/v1/models` is scoped to the key. To keep a personal-use-licence model on local-only routes, put it in its own custom provider and enable that provider only for the keys allowed to use it.
- **Caveat from the docs**: "anyone with a valid harness key can route requests through" custom providers. That reads as tenant-wide and conflicts with the per-key toggles in the source; test it before relying on the restriction.
- **Usage**: every request is logged with model, provider, tokens, latency, fallback information and full bodies. Unknown models cost 0 unless prices are supplied. Hard limits can be set per key.

## 7. Deployment and maturity

- **Image**: `manifestdotbuild/manifest`, port 2099. PostgreSQL is required (`DATABASE_URL`); the bundled compose file ships its own Postgres but an external one works (`docker/DOCKER_README.md`).
- **Multiple replicas**: set `RUN_MIGRATIONS_ON_BOOT=false` on all but one, and use S3-compatible storage for request recordings, since the local volume is single-instance. Rate and concurrency limits are per process. There is a routing-cache sync poller (`routing-core/routing-cache-sync.service.ts`). No Swarm-specific documentation.
- **Outbound calls**: telemetry is on by default (`MANIFEST_TELEMETRY_DISABLED=1` to stop it), plus a daily update check and daily pricing and models.dev syncs.
- **Licence**: MIT.
- **Maturity signals**: 7.7k stars, 76 open issues and pull requests combined, version 6.34.1. There were eight releases in the last 25 days, so it moves fast and the internal API can change under an integration.
- **Local-provider history**: the llama.cpp tile (#1668), private URLs for custom providers (#1584) and the warm-up fix all date from April to June 2026. Open issues include #1818 (the UI does not expose per-model context window) and #1722 (probe returns too many models).

## 8. Limitations and comparisons

**Limitations for routing-only use with local models**
- No embeddings or rerank endpoints.
- Static model lists with no health or loaded-state awareness.
- No pre-request hook.
- Workload names work only through an alias trick or headers.
- No fallback on direct model IDs.
- A 15 s default stream warm-up that fights cold starts.
- An undocumented, fast-changing admin API.
- Management credentials with a 90-day ceiling.
- A default cap of 10 concurrent requests.
- Mandatory request-body recording storage. (**Wrong for 6.31.1**, seen on 2026-12-27: recording can be turned off for each key.)

**LiteLLM proxy**
It has documented runtime model management: `POST /model/new`, `PATCH /model/{model_id}/update` and `POST /model/delete`, which require `store_model_in_db` and therefore a database (https://docs.litellm.ai/docs/proxy/model_management). The public `model_name` is separate from the upstream model and `api_base`, so workload names map natively. From general knowledge, not fetched today: it also covers embeddings, rerank, audio and images, per-key model allowlists, and pre-call hooks. For routing only local servers under an external manager, it fits more closely than Manifest; Manifest's edge is the dashboard, cost tracking and subscription providers.

**llama-swap `peers`**
A static YAML dictionary of upstreams (`proxy` URL plus a `models` list or add/remove regex rules against the peer's catalog, fetched in the background with the last good list kept). Peer models are addressable as `<peer ID>/<model ID>`, and unqualified when unique (https://raw.githubusercontent.com/mostlygeek/llama-swap/main/docs/config.example.yaml, line 1035 onward). It forwards whatever `/v1` path was requested, so embeddings and rerank pass through. It has no per-key restrictions, usage dashboard or cloud providers, and changes mean editing the config file.

## Verdict for routing-only use

**Manifest can:**
- Front several local OpenAI-compatible servers, one custom provider per port.
- Honour explicit `alias/model` names.
- Give each client its own key with provider-level restrictions.
- Fall back to other models on tier routes.
- Log usage per model.
- Be driven by another program through its `api/v1` HTTP API, CLI or MCP server.

**Manifest cannot:**
- Serve embeddings or rerank, so the registry's embedding and rerank models need another path.
- Notice by itself that a model is loaded, unloaded or gone.
- Call out before forwarding to ask for a model load.
- Map a body `model` name to a tier.
- Apply fallback to direct model IDs.

**An external model-serving manager would have to:**
1. Hold a management credential and renew it before the 90-day ceiling.
2. Create, update or delete a custom provider through the `custom-providers` routes whenever a server's port or model set changes, supplying the `models[]` list itself and setting `runtime_context_window`.
3. Set alias and model names so published IDs equal the workload names, and make each upstream accept that name.
4. Toggle `enabled-providers` per key to enforce the local-only rule for personal-use models.
5. Handle load on demand entirely outside Manifest. Either keep every routed model's server already listening, or put a small always-on shim on the inference host as the upstream that holds the request while the model loads. That shim is the llama-swap routing half again.
6. Raise `PROVIDER_TIMEOUT_MS`, `STREAM_WARMUP_MS` and `STREAM_IDLE_TIMEOUT_MS` to cover the worst cold start.
7. Serve embeddings and rerank by a route that bypasses Manifest.

Manifest is workable as the outer gateway and policy layer, but it does not replace llama-swap's request-triggered load and hold; that part must live in the model-serving manager or a shim it owns.

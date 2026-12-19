# Survey of existing projects (2026-12-18)

> Research report from the design session of 2026-12-18, written by a research agent from documentation and source reading. Nothing in it was run against a live system unless it says so. File paths without a link are in the ModelHarbor repository.

## Survey: existing projects for "model-to-engine mapping + memory-aware swap + ready-hold" (fetched 2026-12-18)

No existing project does all three with an external availability callout. The closest are large-model-proxy (generic, memory-aware, holds requests) and llamactl (multi-engine with runtime instances); neither has a pre-load hook, and neither is proven on macOS.

Everything below comes from the pages linked. "n/d" means the page did not document it, so treat it as unverified rather than absent. Stars and release dates are as fetched today.

### Comparison table

| Project | Licence / language | Maturity | macOS / Apple silicon | Heterogeneous engines | Fronts servers it did not start | Memory basis for eviction | Pre-load / pre-forward hook | Runtime add/remove models | Endpoints | Queue / drain on swap |
|---|---|---|---|---|---|---|---|---|---|---|
| llama-swap (baseline) | MIT, Go | 6.5k stars, pushed today | yes (known to you) | yes, any command | — | — | `cmd` wrapper only | — | — | — |
| [llama.cpp router mode](https://raw.githubusercontent.com/ggml-org/llama.cpp/master/tools/server/README.md) | MIT, C++ | part of llama.cpp | yes | no, llama.cpp children only | no | count (`--models-max`, LRU); optional measured `--models-memory-margin` via short-lived child processes | none documented | partial: `POST /models` downloads, `GET /models?reload=1` rescans; README also says restart after adding to cache | chat, completions, infill; routed by `model` field | autoloads; "a model that is serving requests is never unloaded"; whether a request blocks during load is unverified ([race reports](https://github.com/ggml-org/llama.cpp/issues/20137)) |
| [large-model-proxy](https://github.com/perk11/large-model-proxy) | GPL-2.0, Go | 88 stars; 0.8.0, 2026-09-02 | untested ("might work"); relies on Unix process groups | yes, any command (llama.cpp, vLLM, Docker, A1111) | n/d; built around `Command` | declared `ResourceRequirements` against `ResourcesAvailable`; optional `CheckCommand` reports live free values (experimental) | no pre-start hook; `HealthcheckCommand`, `KillCommand` | no; JSONC config, management API read-only | chat, completions, models; per-service ports for anything else | yes, holds connections while starting or waiting for resources |
| [llamactl](https://github.com/lordmathis/llamactl) | MIT, Go + React | 164 stars; v0.23.1, 2026-11-26 | yes | llama.cpp, MLX, vLLM, custom OpenAI-compatible backends | n/d | count only (`max_running_instances`, LRU, idle timeout) | none documented | yes via UI; REST API implied by Swagger, not confirmed | chat, Anthropic messages | on-demand start with 120 s timeout; waiting implied |
| [local-engine-router](https://pypi.org/project/local-engine-router/) | MIT, Python | [3 stars](https://github.com/rxxusp/local-engine-router), 57 commits; 0.7.1, 2026-09-12 | "router runs"; verified only on DGX Spark | yes: `generic_process`, `api_swap` (LM Studio, TabbyAPI), Ollama, systemd units | yes (`api_swap`, external systemd unit) | waits for free memory to plateau (psutil); no fit check; one engine at a time only | none | no for static models; `POST /admin/discover` refreshes discovered ones | chat, completions, embeddings, messages; no rerank | yes, drains in-flight (`drain_timeout_s` 30 s) |
| [Olla](https://github.com/thushan/olla) | Apache-2.0, Go | 355 stars; v0.2.0, 2026-11-24 | yes | yes, as a router: Ollama, LM Studio, llama.cpp, oMLX, vLLM-MLX, LiteLLM, generic | yes, that is all it does | none; no load/unload | none | no; static endpoints, [periodic model discovery](https://thushan.github.io/olla/concepts/model-unification/) | chat, Anthropic, embeddings, rerank | no queue; retries, circuit breakers |
| [GPUStack](https://github.com/gpustack/gpustack) | Apache-2.0, Python | 6.3k stars; v2.3.1, 2026-11-11 | **no**: "macOS is not supported for worker nodes"; [Linux only](https://docs.gpustack.ai/latest/installation/requirements/) | vLLM, SGLang, TensorRT-LLM, custom | n/d | VRAM allocation scheduling | n/d | yes (UI/API) | OpenAI-compatible | no scale-to-zero documented |
| [LocalAI](https://github.com/mudler/LocalAI) | MIT, Go | 51k stars; 5.0, Nov 2026 | yes (DMG, Metal) | yes, but its own backends (llama.cpp, MLX, vLLM, 80+) | n/d | [count-based LRU](https://localai.io/docs/models/vram-management/) (`--max-active-backends`); states it "cannot reliably estimate VRAM usage"; idle/busy watchdogs | none documented | yes, gallery install at runtime | chat, embeddings, rerank | eviction retries until busy model is idle (30 x 1 s) |
| [Ollama](https://docs.ollama.com/faq) | MIT (not fetched), Go | very mature | yes, including MLX | no, own runners | no | own fit estimate; unloads idle models, queues until the new one fits | none | yes (pull/create API) | chat, embeddings | `OLLAMA_MAX_QUEUE` 512, then 503 |
| [LM Studio / llmster](https://lmstudio.ai/docs/developer/core/headless) | proprietary (not stated on page) | active | yes | own llama.cpp + MLX engines | no | n/d; [auto-evict](https://lmstudio.ai/docs/developer/core/ttl-and-auto-evict) keeps at most one JIT model; TTL default 60 min | none | [`POST /api/v1/models/load`](https://lmstudio.ai/docs/developer/rest/load) by model identifier only, no path; [`lms import`](https://lmstudio.ai/docs/cli/local-models/import) supports `--symbolic-link` / `--hard-link` | chat, embeddings | JIT load on request |
| [oMLX](https://github.com/jundot/omlx) | Apache-2.0, Python + Swift | 26k stars; v0.8.7, 2026-12-18 | Apple silicon only | no, itself only (MLX, lists GGUF) | n/a | total process memory limit (default RAM minus 8 GB), `--memory-guard`, LRU, per-model TTL, pinning; measured vs estimated n/d | none | yes: [`POST /admin/api/reload`](https://raw.githubusercontent.com/jundot/omlx/main/docs/admin-api.md) rescans; `POST /admin/api/models/{id}/load` and `/unload` | chat, completions, Anthropic, embeddings, rerank | FCFS scheduler; behaviour during load n/d |
| [mlx-omni-server](https://github.com/madroidmaq/mlx-omni-server) | MIT, Python | 745 stars | Apple silicon | no | no | none documented | none | discovers HF cache | chat, embeddings, audio, images; no rerank | n/d |
| [LiteLLM `async_pre_call_hook`](https://docs.litellm.ai/docs/proxy/call_hooks) | MIT core, Python | mature | yes | router only | yes | none | **yes**: async Python hook before each call; can modify or reject; awaiting HTTP is inferred from `async def`; no documented timeout | yes (model API) | all | none |
| [Envoy `ext_authz`](https://www.envoyproxy.io/docs/envoy/latest/configuration/http/http_filters/ext_authz_filter) | Apache-2.0, C++ | mature | yes | generic | yes | none | **yes**: external check per request, can receive body (`with_request_body`); timeouts are sub-second by default (200 ms gRPC), so long holds need retuning | n/a | all | no |
| [Sablier](https://github.com/sablierapp/sablier) | AGPL-3.0, Go | 3.2k stars; ~1.22.1 | n/d | generic workloads | n/a | none; idle-based only | blocking strategy holds until ready (default timeout 1 min) | n/a | all HTTP | providers: Docker, Swarm, Kubernetes, Podman, systemd, Proxmox LXC, Nomad, ECS; **no launchd or plain process** |

Not fetched, so unverified: Traefik ForwardAuth and nginx `auth_request` (same pattern as `ext_authz`). launchd socket activation exists ([`launch_activate_socket`](https://developer.apple.com/documentation/xpc/launch_activate_socket.md)), but the daemon must be written to take over launchd's socket, which stock inference servers are not, and it has no memory awareness.

### 1. Closest existing project, and what it lacks

- **large-model-proxy** is closest in design: arbitrary commands, a resource ledger, live free-memory probing through `CheckCommand`, LRU stop, and holding connections until healthy. It lacks:
  - macOS testing;
  - attaching to engines that load their own models (oMLX, LM Studio);
  - a runtime model API;
  - a pre-start hook;
  - embeddings/rerank on the unified OpenAI port (per-service ports only).
  It is also GPL-2.0.
- **llamactl** is closest on engine coverage and runtime instance creation, on macOS, under MIT. It lacks memory awareness (count plus LRU only), a hook, and documented external-engine handling.
- **local-engine-router** is the only one that both starts processes and calls engines' own unload APIs, with draining. It is strictly one engine at a time, has 3 stars, and is unproven on macOS.
- **llama-swap** remains the most mature generic option. Its gaps are the ones you already know.

### 2. What is genuinely unserved

- **A memory ledger across engines that own their own models.** Nothing combines "processes I start" with "models inside oMLX or LM Studio that I load/unload by API" in one budget on unified memory. local-engine-router does both but only one at a time; oMLX's guard covers only its own process.
- **A pre-load callout to an external catalog** ("is X on the SSD; if not, make it so, and report progress"). No surveyed manager has one. Only gateway-level hooks (LiteLLM, `ext_authz`) exist, and they run per request, not per load, with no notion of load state.
- **Inventory pulled from an external source at runtime** rather than a static config. llamactl and oMLX come nearest (UI/API, directory rescan); none polls a catalog endpoint.
- **Measured memory** is rare: llama.cpp's `--models-memory-margin` (llama.cpp only) and large-model-proxy's `CheckCommand` (free memory, experimental). The rest count models or trust declared sizes.

### 3. llama-swap's `cmd` wrapper versus a true pre-load hook

The wrapper works today and needs no fork: llama-swap already holds the request until the health check passes, so a wrapper that answers 503 while the catalog copies the model, then `exec`s the engine, gives a ready-hold with an external callout.

Its limits compared with a real hook:

- **Ordering.** It runs after llama-swap has decided to swap and evicted other models, so a failed or slow copy has already cost a loaded model. A hook would run before eviction.
- **Failure reporting.** "Not available" surfaces only as a health-check timeout or process exit, not as a clean 4xx with a reason to the client.
- **Timeout coupling.** Copy time shares the health-check timeout with engine start-up, so that timeout must be sized for the largest copy.
- **Process-per-model only.** It cannot cover engines that load their own models (oMLX, LM Studio), where no process is started. Those need an API-level hook (`/admin/api/models/{id}/load`, `/api/v1/models/load`).
- **No inventory.** It cannot keep unavailable models out of `/v1/models`.

A per-request hook at the gateway (LiteLLM, `ext_authz`) fixes failure reporting and listing but knows nothing of load state or memory. A purpose-built service would put the callout between "model chosen" and "evict/load", which is the one position neither approach reaches.

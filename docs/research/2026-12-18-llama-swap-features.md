# llama-swap feature inventory (state as of 2026-12-18)

> Research report from the design session of 2026-12-18, written by a research agent from documentation and source reading. Nothing in it was run against a live system unless it says so. File paths without a link are in the ModelHarbor repository.

All items below were fetched today from the repo (`github.com/mostlygeek/llama-swap`, `main`). The project is far larger than the "small Go proxy" it used to be: 803 commits, a release every 2-4 days, and features well beyond process swapping (auth and grants, peers, selectors, a capacity router, a Kubernetes backend, an MCP endpoint).

Source abbreviations:
- README: https://github.com/mostlygeek/llama-swap
- CFG: https://raw.githubusercontent.com/mostlygeek/llama-swap/main/docs/config.example.yaml (the root `config.example.yaml` now only says "Moved to docs/config.example.yaml")
- REL: https://github.com/mostlygeek/llama-swap/releases
- KB/…: https://raw.githubusercontent.com/mostlygeek/llama-swap/main/docs/kb/guides/…
- SRC/…: https://raw.githubusercontent.com/mostlygeek/llama-swap/main/internal/…

Caveat on method: pages were read through a summarising fetcher, so wording is paraphrased and the config file's long comments were condensed. Key names and defaults are as reported from CFG; spot-check any that become load-bearing.

## 1. Core behaviour

- **Model to process mapping**: the request's `model` is matched to a key under `models` or to one of its `aliases`; each model has a `cmd` that llama-swap starts and a `proxy` URL it forwards to (README, CFG). The model comes from the JSON body, from multipart form data (`/v1/audio/transcriptions`, `/v1/images/edits`), or from the query string on GET routes; `/v1/realtime` also accepts `?model=` or the first `session.update` event (SRC/server/server.go). Form-urlencoded bodies are also handled (REL v283).
- **Resolution order**: profile pins, then aliases, filters and routing (KB/routing/profiles-and-selectors.md). Selectors (virtual IDs) resolve to a concrete target per request.
- **Cold start**: the process is exec'd, then `checkEndpoint` (default `/health`) is polled about once per second after an initial 250 ms until it returns 200; requests are held until then (SRC/process/process_command.go, KB/model-runtime/writing-cmd.md). `healthCheckTimeout` defaults to 120 s (minimum 15); a changing `progress` value in a non-200 JSON health body resets the countdown.
- **Swap semantics**: with no routing configured, one model runs at a time (KB/routing/groups-and-matrix.md). Three router engines exist under `routing.router.use`: `group` (default), `matrix`, `capacity`.
- **Queuing**: "The router serializes model swaps and queues requests until the selected model is ready" (KB/routing/capacity-and-queues.md). The queue is FIFO with an optional per-model priority map (`routing.scheduler.settings.fifo.priority`, higher first).
- **Concurrency limits**: per-model `concurrencyLimit` (CFG says values above 0 override an internal default of 10) and top-level `globalConcurrencyLimit` (default 0, no limit). Excess requests get HTTP 429 immediately; they are not queued. A websocket session counts as one request while open.
- **In-flight requests on swap**: a model with in-flight requests is not evicted by a swap; the new request waits and is retried when the busy model finishes. This is documented for matrix and capacity, and the base router shared by all three engines gates eviction on in-flight counts (SRC/router/base.go). v280 notes "Router eviction favors idle models over busy ones."
- **In-flight requests on unload/pause/TTL**: explicit unload does not drain: "In-flight requests being served by an unloaded process are not waited for. Stop kills the upstream" (SRC/router/base.go). Pause stops running requests with the model. The TTL timer skips unloading while in-flight is non-zero (SRC/process/process_command.go).
- **Client disconnect**: a queued request is pruned from the scheduler when the client goes away (SRC/router/base.go; REL v281 for passthrough requests).
- **Loading feedback**: `sendLoadingState` streams loading messages, including "Queue position: #N", into the reasoning field of a streaming chat response. Once that 200 is committed, a start failure is reported inside the stream.

## 2. Config keys (all from CFG unless noted)

**Top level, general**
- `logLevel` (info), `logTimeFormat` (""), `logToStdout` ("proxy"; list of proxy/upstream/http, or both/none; read only at startup).
- `healthCheckTimeout` (120), `startPort` (5800, base for `${PORT}`), `sendLoadingState` (false).
- `globalTTL` (0 = never), `unloadTimeout` (10 s grace before force kill), `globalConcurrencyLimit` (0), `maxRequestBodyMB` (250, HTTP 413 above), `includeAliasesInList` (false).
- `metricsMaxInMemory` (1000), `captureBuffer` (5 MB; 0 disables), `store.path`, `store.persistCaptures` (SQLite persistence for activity and captures).
- `ui.activity.session_id` (headers used as session IDs), `helpagent.disable` (hides Help page and `/api/mcp`).
- `macros` (user macros; reserved: `PORT`, `PID`, `MODEL_ID`; `${env.VAR}` reads the environment and fails load if unset).
- `hooks.on_startup.preload` (model IDs to load at start), `hooks.on_startup.profile` (profile to activate at start and after reload).
- `upstream.ignorePaths` (RE2 patterns that do not trigger a swap on `/upstream`).

**Auth and security**
- `apiKeys` (list; empty = no auth), or `auth` (ordered hook chain: `apiKeys`, `authFile` with per-key roles/grants and SHA-256 hashed keys, `allow`). The two cannot be combined.
- `grants` (hooks `sourceIP`, `keyName`, `header`, `rules` with a small expression language; options `allowHeaderFlag`, `skipCapture`). New in v284.
- `security.cors.*` (allowedOrigins, allowCredentials, allowPrivateNetwork, allowedMethods, allowedHeaders, exposedHeaders, maxAge).
- `tailcat.*` (allow, models, admin, debug): a private overlay listener enabled with `-listen-tailcat`.

**Performance monitoring**
- `performance.disabled`, `performance.every` (5s), `performance.disableIdlePause`, `performance.monitors[]` (`sysmon`, `nvidia-smi`, `rocm-smi`, `mactop`, `xpu-smi`, `lactd`, `ioreg`, `d3dkmt`, `sysfs`). Marked experimental (REL v278).

**Per model (`models.<id>`)**
- `cmd` (required), `cmdStop`, `proxy` (default `http://localhost:${PORT}`), `env`, `macros`.
- `checkEndpoint` (`/health`; `"none"` skips), `ttl` (-1 = use globalTTL, 0 = never), `unloadTimeout`.
- `aliases`, `useModelName`, `unlisted`, `name`, `description`, `metadata` (appears under `meta.llamaswap` in `/v1/models`).
- `filters.stripParams`, `filters.setParams` (key ending `?` sets only if absent), `setParamsByID` (creates aliases with different parameters).
- `concurrencyLimit`, `sendLoadingState` (per-model override).
- `timeouts.{connect,keepalive,responseHeader,tlsHandshake,idleConn}`, `disableKeepAlives`, `disablePassthroughAuth`, `compat.ignoreWebsockets`.
- `capabilities.{in,out,tools,reranker,context,reasoning,reasoning_efforts,voices,disableAuto}` (auto-discovered from llama-server and vLLM when unset).
- `capacities` and `evict_cost` (for the capacity router).

**Routing**
- `routing.router.use`: `group` | `matrix` | `capacity`.
- `routing.router.settings.groups.<name>.{swap,exclusive,persistent,members}` (defaults true/true/false; a model is in at most one group).
- `routing.router.settings.matrix.{vars,evict_costs,sets}`: a DSL (`&`, `|`, parentheses, `+ref`, `+auto:orphans`) listing allowed concurrent combinations; a solver picks the lowest-eviction-cost set.
- `routing.router.settings.capacity.pools`: named integer pools; any combination that fits is allowed.
- `routing.scheduler.use: fifo` and `settings.fifo.priority`.
- `profiles.<name>.{description,pins}` and `selectors.<id>.{strategy,targets,settings}` with strategies `warm`, `pin`, `spillover`, `fit`.

**Peers**
- `peers.<id>.{proxy,models,apiKey,enablePassthroughAuth,timeouts,filters,tailcatKey}` and `catalog.{path,refresh,limit,transitive}`.

**CLI flags** (https://raw.githubusercontent.com/mostlygeek/llama-swap/main/llama-swap.go): `-config`, `-config-dir`, `-listen` (TCP or `unix://`), `-tls-cert-file`, `-tls-key-file`, `-listen-tailcat`, `-watch-config` (polls every 2 s), `-validate`, `-version`. SIGHUP also reloads. A bad config on reload is rejected and the current one stays.

Profiles are still present, but changed meaning: they are now named sets of model-ID pins, not the old `profile:model` prefix.

## 3. HTTP endpoints (README and SRC/server/server.go)

- **OpenAI**: `/v1/chat/completions`, `/v1/completions`, `/v1/responses`, `/v1/embeddings`, `/v1/models`, `/v1/audio/speech`, `/v1/audio/transcriptions`, `/v1/audio/voices`, `/v1/realtime` (websocket), `/v1/images/generations`, `/v1/images/edits`.
- **Anthropic**: `/v1/messages`, `/v1/messages/count_tokens`.
- **llama-server**: `/v1/rerank`, `/v1/reranking`, `/rerank`, `/reranking`, `/infill`, `/completion`, `/models`, `/props`.
- **Other upstream APIs**: `/sdapi/v1/txt2img`, `/sdapi/v1/img2img`, `/sdapi/v1/loras`; `/audioapi/v1/tasks/run`, `/audiocpp/`; `/comfyui/`.
- **Passthrough**: `/upstream/{model}/{path}` (selectors not supported there).
- **Management**: `GET /running`, `GET /unload`, `POST /api/models/unload`, `POST /api/models/unload/{model}`, `POST /api/models/pause`, `POST /api/models/resume`, `GET /api/profiles`, `PUT /api/profiles/active`, `POST /api/inflight/{id}/cancel`, `GET /api/peers`, `POST /api/peers/{peer}/refresh`, `GET|DELETE /api/captures/{id}`, `GET /api/version`, `GET /api/hardware`, `GET /api/performance`, `GET /api/metrics/{activity,stats,overview,diagnostics}`, `GET /api/events` (SSE), `/api/mcp`.
- **Health and metrics**: `GET /health`, `GET /wol-health`, `GET /metrics` (Prometheus; 503 when performance monitoring is disabled).
- **Logs**: `GET /logs`, `/logs/stream`, `/logs/stream/{proxy|upstream|http|<model_id>}`.
- **Web UI at `/ui/`**: Models page (Local, Peers, Selectors, Profiles tabs; load/unload; Pause/Resume), Logs, Activity (filters, token and error charts, prefill/decode timings, in-flight list with cancel, request captures), Performance (GPU/CPU), Playground (chat, Messages, Responses, Realtime), Help agent. UI sign-in is by API key (REL v281).

Not verified: the JSON shape of `/running` and `/v1/models`, and the exact status for an unknown model on the normal path (the README troubleshooting text says "model not found"; the status code was not visible).

## 4. Process management

- **Exec**: `cmd` is split into arguments and exec'd directly, not through a shell; the parent environment is inherited and `env` appended; stdout/stderr go to the upstream log (SRC/process/process_command.go).
- **Stop**: if `cmdStop` is set it runs (with `${PID}` substituted); otherwise SIGTERM to the whole process group on Unix, or `taskkill /t /pid` on Windows. After the graceful timeout (`unloadTimeout`, default 10 s) it force-kills the group (SIGKILL, or `taskkill /f /t`). (SRC/process/process_command.go, SRC/process/runtime_windows.go.) CFG's `cmdStop` comment mentions 5 seconds; treat the exact default as unverified between 5 and 10.
- **Windows**: child processes are created without a console window, and llama-swap puts itself in a Job Object with kill-on-close so children die with it (SRC/process/treecleanup_windows.go).
- **Docker/Podman**: run the container from `cmd` and set `cmdStop: docker stop ${MODEL_ID}`; without it only the `docker run` client is stopped and the container can keep its VRAM (KB/model-runtime/ttl-and-unloading.md). Official images: `unified-cuda13`, `unified-cuda`, `unified-vulkan`, plus legacy `cuda`, `cpu`, `vulkan`, `intel`, `musa` (README).
- **Crash handling**: no auto-restart. An exit during startup returns "upstream command exited prematurely". An exit while ready sets the state to stopped and logs "upstream process exited unexpectedly"; the next request starts it again. While not ready the process handler returns 503; upstream proxy errors return 502.
- **States**: stopped, starting, ready, stopping, shutdown (SRC/process/process.go).
- **TTL**: a one-second ticker unloads after `ttl` seconds idle, skipping while requests are in flight.
- **Shutdown**: SIGINT/SIGTERM give a 30 s graceful shutdown that stops all upstreams.
- **On config reload**: a new server is built and the old one shut down; the docs note processes "can briefly overlap". Whether running models are always stopped on reload was not confirmed; open issue #1202 "enable differential reloads" suggests they are.

## 5. Non-llama.cpp upstreams and external servers

- Named in the README: llama.cpp forks (ik_llama), vLLM, stable-diffusion.cpp, whisper.cpp, audio.cpp, ComfyUI, TabbyAPI. The KB also names SGLang and Ollama's OpenAI endpoint: any server with an OpenAI-compatible port and a route that returns 200 works.
- MLX servers (mlx_lm.server, oMLX) are not named in the pages read. They fit the generic pattern, but that is my inference, not a documented claim.
- **Fronting a server it did not start**: `cmd` is required for a local model, so there is no documented proxy-only model. The supported route is `peers`: a peer is just a base URL (another llama-swap or an API provider), with model discovery from its `/v1/models`, optional `apiKey`, and filters. llama-swap does not load, unload or swap anything on a peer. Open issue #1336 asks to show externally-run servers in the UI, which confirms they are not tracked today.
- Extras in the repo: `cmd/kubeswap` (runs backends as Kubernetes pods, with a Helm chart), `cmd/wol-proxy` (Wake-on-LAN front), `cmd/vllm-wrapper`.

## 6. Limitations relevant to a replacement

- **No measured memory awareness**: the capacity router uses user-declared integer units; "llama-swap does not measure actual usage or assign GPUs" (KB/routing/groups-and-matrix.md).
- **No model downloads or file management**: the GGUF must already exist (KB/model-runtime/writing-cmd.md).
- **Config is a YAML file**: no UI or API to edit models (open #590, #1117). No llama-server-compatible load/unload API (#1414) and no API that reports loading state (#541, #871).
- **No auto-restart** after a crash, and no crash history (#1167).
- **Unload cuts in-flight requests**; only swaps wait for them.
- **Single host for process control**; multi-host is by peering whole instances or by KubeSwap.
- **Other open items**: `/upstream` metrics polling keeps a model loaded forever (#1135); no pause between evict and next start (#1489); no per-key usage attribution (#972). 77 open issues (the API counts 138 including PRs).

## 7. Size and licence

- MIT licence. Created 2024-10-04; 6.5k stars, 603 forks; last push 2026-12-18.
- Latest release v284, shown as "17 Dec" (year not displayed; 2026 inferred from the push date).
- Language bytes (GitHub API): Go 3,106,470; Svelte 647,359; TypeScript 543,143; Shell 116,153; Python 55,182. That is roughly 90-110k lines of Go including tests (my estimate from bytes; no line count was available) plus a Svelte UI of about 1.2 MB.
- The original core (exec a command, health-check, proxy, TTL, groups) is a small fraction of that; most of the bulk is auth, peers, routers, monitoring, activity/captures, MCP, KubeSwap and the UI.

## "llama-proxy"

I found no established project called "llama-proxy" in this role; searches return llama-swap, plus alternatives such as llama.cpp's own router mode (`llama-server --models-dir` with `/models/load` and `/models/unload`) and `perk11/large-model-proxy`. The name in the user's request is most likely a slip for llama-swap. (Based on one search, so not exhaustive.)

## Consolidated capability checklist

1. Start an upstream process on demand from the request's `model`.
2. Model aliases, and `useModelName` rewrite to the upstream's name.
3. Health-check gating with timeout and progress reporting.
4. Hold and queue requests during load; FIFO with per-model priority.
5. Single-model swap by default.
6. Groups: swap / exclusive / persistent.
7. Matrix DSL of allowed concurrent sets with eviction-cost solver.
8. Capacity router with declared resource pools and eviction costs.
9. Swaps wait for in-flight requests on the model to be evicted.
10. Per-model and global concurrency limits with 429.
11. Idle TTL unload, per model and global.
12. Manual unload (all / one), pause / resume, cancel an in-flight request.
13. Startup preload and startup profile.
14. Graceful stop: SIGTERM to process group or `taskkill`, custom `cmdStop`, timeout, force kill.
15. Windows job-object cleanup; Docker/Podman via `cmdStop`.
16. Auto port assignment (`${PORT}`), user macros, `${env.*}`, `${MODEL_ID}`, `${PID}`.
17. Per-model environment variables.
18. Request filters: strip params, set params, set-if-absent, per-alias param sets.
19. Unlisted models; name, description, metadata and capabilities in `/v1/models`; capability auto-discovery.
20. Loading-state streaming to chat clients with queue position.
21. OpenAI endpoints: chat, completions, responses, embeddings, audio speech/transcriptions/voices, images, realtime websocket.
22. Anthropic `/v1/messages` and `count_tokens`.
23. llama-server endpoints: rerank, infill, completion, props.
24. SD API, audio.cpp and ComfyUI routes.
25. `/upstream/{model}` passthrough with ignore paths.
26. Profiles (switchable pin sets) and selectors (warm, pin, spillover, fit).
27. Peers: remote instances/providers with catalog discovery, API key injection, filters.
28. API keys, auth file with roles and hashed keys, grants by IP/key/header, CORS, TLS, Unix socket listen.
29. Config hot reload (`-watch-config`, SIGHUP), `-validate`, `-config-dir`.
30. Logs: proxy, upstream, HTTP and per-model streams.
31. Activity metrics with token and timing data, SQLite persistence, request captures.
32. Prometheus `/metrics` and hardware/GPU performance monitoring.
33. Web UI: models, logs, activity, performance, playground, help agent.
34. MCP endpoint (`/api/mcp`).
35. Per-model proxy timeouts and keep-alive controls; request body size limit.
36. Kubernetes backend (KubeSwap), Wake-on-LAN proxy, Tailcat private listener.

## Not verified from a primary source

- Exact JSON of `/running` and `/v1/models`; HTTP status for an unknown model.
- Default graceful stop time (5 s per the `cmdStop` comment vs 10 s `unloadTimeout`).
- Whether a config reload always stops running models.
- The "internal default of 10" for per-model concurrency (from the CFG comment only; not seen in source).
- In-flight handling for the `group` router specifically (inferred from the shared base router, not stated in docs).
- Go line count (estimated from bytes).
- MLX server compatibility (inferred).
- Release year for v275-v284.
- KB pages not read: api-keys-and-auth, kubeswap, tailcat, performance-monitoring, mcp-endpoint, v1-realtime, proxy-timeouts.

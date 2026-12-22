# Berth plan

The source of truth for what is built, what is next and what is unverified. Decisions and their reasons are in [design.md](design.md).

## Build order

Each step is usable alone.

| Step | What | State |
|---|---|---|
| 1 | Front door with the local model source and `llama-server` only, its models and workloads read from a hand-written file: listen, check the key, read `model`, start an instance, hold, forward and stream, queue, idle unload, evict inside the memory budget, `/v1/models`, state. Embeddings and rerank pass through | Started: `berth check` and the settings in [configuration.md](configuration.md) are built, and so are the transport, the scheduling of loads and the `llama-server` launcher ([design.md](design.md), "Transport", "How loads are scheduled" and "Engine instances"). Nothing connects them to HTTP yet (issue 6), so nothing is served |
| 2 | Management API and a small web UI: register models, edit workloads and model defaults, export and import, state, manual unload. See [design.md](design.md), "Workloads, the management API and the UI" | Not started |
| 3 | oMLX: attach, load and unload through its API, with its memory pool inside the shared budget. Select the draft at runtime for the requested engine profile and handle reloads when switching settings | Not started |
| 4 | The catalog model source: inventory and prepare against ModelHarbor's host agent, inventory kept on disk for outages, state with workloads, release. See the [hook contract](hook-contract.md) | Not started |
| 5 | Sync workload names from Berth to the LLM gateway on the user's click. Until then they are added there by hand | Not started |
| 6 | Hosts view: one Berth's UI manages the Berths of other inference hosts. Not before there is a second host | Not started |

Steps 3 and 4 do not depend on each other. oMLX comes first because one memory budget across `llama-server` and oMLX is what other projects lack, so it is what makes Berth worth running alone.

**The first use on the real inference host comes after step 4.** The hook listener runs only with the catalog model source, so before that ModelHarbor cannot see which files Berth uses and could remove them. Until then, only approved tests run there, on model files ModelHarbor does not manage.

## Step 1 settles

The design leaves these to the first build step. Each has a proposal; record the choice in [design.md](design.md) when it is made.

| Question | Proposal |
|---|---|
| HTTP server and client library | **Settled**: `aiohttp` for both. See [design.md](design.md), "Transport" |
| Unknown model name | `404` with an OpenAI-style error |
| Catalog refuses (step 4) | `503` with the reason and no `Retry-After` |
| A model that can never fit the budget or its pool | Listed under `rejected` in state; a request for it gets `503` with that reason |
| Engine fails to start, or dies while loaded | The waiting requests get `502`; the load is forgotten and the next request tries again. No restart loop |
| `Retry-After` value | The catalog's `retry_after_s` when a copy is running, else a fixed 10 s |
| `/v1/models` | The engine-neutral OpenAI list plus one extra object per model: kind, loaded or not, on the serving tier or not |
| Readiness and running requests | Readiness from the engine's health endpoint; running requests counted by Berth itself. The engine is asked only after a dropped request ([design.md](design.md), "A dropped request") |
| Key files | Re-read when they change, without a restart |
| Child processes | **Settled**: stopped when Berth stops; found and stopped at start if a crash left any. See [design.md](design.md), "Engine instances" |

## Unverified

Everything that touches an engine, a catalog or the inference host, except the transport and what [design.md](design.md) lists under "What `llama-server` does". In particular, taken from documentation and source reading only, not from a run:

- oMLX's load, unload and reload endpoints and what it reports while a model loads.
- The configuration checks, the transport, the scheduling and the launcher on macOS, with issue 9. All were tested on Windows; on Linux only with the fake engines, and the scheduling not at all.
- The `llama-server` findings on the build and platform the inference host uses: they were seen on one Windows build. Rerank with a real rerank model.
- Embeddings and rerank inputs over 2048 tokens. Berth raises `--batch-size` and `--ubatch-size` to the context length for them.
- Whether the LLM gateway's 15-second limit counts the empty comment lines of `--sse-ping-interval`. If it does not, a long prompt on `llama-server` can exceed it.
- That `--model-draft` alone turns drafting on. Its source works out the kind of draft from the draft's own metadata.
- Whether oMLX keeps generating after a client leaves, and how it reports that. Check in step 3.
- The overhead factor per engine: how much memory a model uses beyond its file size, with its context.
- The LLM gateway's timeouts against the hold limit, and what it does with a `503` and `Retry-After` ([design.md](design.md), "What the LLM gateway does with Berth's answers").
- oMLX's own loading, eviction, idle and pinning behaviour, how to keep it from acting beside Berth, and the catalog agent's rescan unloading its models ([design.md](design.md), "Engines that manage themselves").
- Process handling on macOS, with issue 9. With the inference host's `llama-server`: that `SIGTERM` ends it within 10 s, also during an answer (a real one was only stopped on Windows, where it is ended at once). Under launchd: children stopped when Berth stops, whether launchd itself ends them when Berth crashes, and if not, that the next start does; and that launchd gives Berth more than 10 s to stop.
- Through Berth, verify that a profile with drafting off can serve without a draft, a profile with drafting enabled waits for or receives its matched draft, and switching profiles protects both the target and any draft actually loaded. A missing or incompatible draft for a drafting-enabled profile must produce a readiness error instead of switching to a plain load.

## Open questions

- Where step 5 keeps the LLM gateway's admin key, and whether the sync belongs in Berth once several hosts offer the same workload name.
- How ModelHarbor describes more than one serving tier, one per inference host (its issue 134). Needed before a second host uses it.
- Measured memory in place of the declared estimate.
- Whether a workload may name a second artifact to fall back to while the first is made ready.
- LM Studio and other engines.

## What changed

| Date | Change |
|---|---|
| 2026-12-22 | Scheduling built (issue 4): shared loads, admission, eviction, draining, queues, idle unload, resident models, unload and reload by hand. The choices made are in [design.md](design.md), "How loads are scheduled". |
| 2026-12-22 | Launcher built (issue 5): Berth starts, watches and stops `llama-server`, and cleans up after a crash. The command template may no longer contain `--kv-unified`, `--api-key-file`, `--no-slots`, `--log-file` or `--log-prompts-dir`. |
| 2026-12-22 | Decided: the place of a dropped request that was not streamed stays taken until the engine has stopped working on it. |
| 2026-12-22 | Transport chosen and proved (issue 3): `aiohttp` for both sides, with the checks and what `llama-server` was seen to do in [design.md](design.md). |
| 2026-12-22 | `berth check` built (issue 2): the host config, `workloads.json`, engine profiles, memory fit and the `llama-server` command line, described in [configuration.md](configuration.md). An engine now has a `type` in place of `kind`. |
| 2026-12-22 | Design session on serving behaviour: load settings and shared loads, `memory_gb`, the `task` setting, draining a busy model, resident models load at start and are reloaded by hand, context length per request with a default and a maximum, saves that cannot run are refused, browsers through a reverse proxy, rewriting the `model` field, one JSON file for workloads, the management API on the client address, and no use on the real host before step 4. State in the [hook contract](hook-contract.md) gives each load an `id` and `names`; ModelHarbor's adapter has to follow. |
| 2026-12-21 | [Hook contract](hook-contract.md): defined what counts as the catalog not answering (its agent sends `502` while its service is down) and the engine type names. The example config calls the catalog's agent on port 8770, as ModelHarbor's example does; 8766 is the default port of ModelHarbor's MCP server. |
| 2026-12-21 | Berth owns workloads, engine choice and engine profiles, with a management API and a small web UI, and runs without a catalog. ModelHarbor becomes an optional model source. The [hook contract](hook-contract.md) now works by alias: inventory lists models and matching drafts, prepare takes an alias and a draft, state reports workloads. New build order: the editor is step 2, the catalog moves to step 4, the hosts view is step 6. Reasons and rejected options are in [design.md](design.md). |
| 2026-12-21 | The engine profile setting is named `drafting` in the design, glossary and example config, as in the hook contract, and is allowed for oMLX. State gained a `loading` list, and release is refused while a model is loading. |
| 2026-12-19 | Defined draft ownership and profile-scoped readiness in the [hook contract](hook-contract.md). ModelHarbor matches and prepares the draft, and Berth selects it when loading a profile that enables drafting. |
| 2026-12-19 | After an independent read of the repository: clarified which engine is chosen and by whom, shared loads, the memory pool, loading while the catalog is down (paths in the inventory), the separate hook listener and its token, and self-managing engines. Added "Step 1 settles". |
| 2026-12-19 | Research from the design session and ModelHarbor's earlier serving design copied into [research/](research/). `AGENTS.md` now describes the two related repositories. |
| 2026-12-19 | Repository created with the design, the draft hook contract and a Python skeleton. |

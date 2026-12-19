# Berth plan

The source of truth for what is built, what is next and what is unverified. Decisions and their reasons are in [design.md](design.md).

## Build order

Each step is usable alone.

| Step | What | State |
|---|---|---|
| 1 | Front door with a static inventory file and `llama-server` only: listen, check the key, read `model`, start an instance, hold, forward and stream, queue, idle unload, evict inside the memory budget, `/v1/models`, state. Embeddings and rerank pass through | Not started |
| 2 | Inventory and prepare against a catalog; inventory kept on disk for outages; release. The catalog side is built in ModelHarbor's host agent | Not started |
| 3 | oMLX: attach, load and unload through its API, with its memory pool inside the shared budget | Not started |
| 4 | In the catalog: workload pages, default engine and engine profile per artifact, then a sync of workload names to the LLM gateway on the user's click | Not started |

## Step 1 settles

The design leaves these to the first build step. Each has a proposal; record the choice in [design.md](design.md) when it is made.

| Question | Proposal |
|---|---|
| HTTP server and client library | One async library pair that streams without buffering; chosen by a short spike against `llama-server` |
| Commands | `berth serve --config <path>`, `berth check --config <path>` (validate the host config and inventory, start nothing) |
| Unknown model name | `404` with an OpenAI-style error |
| Catalog refuses | `503` with the reason and no `Retry-After` |
| A model that can never fit the budget or its pool | Listed under `rejected` in state; a request for it gets `503` with that reason |
| Engine fails to start, or dies while loaded | The waiting requests get `502`; the load is forgotten and the next request tries again. No restart loop |
| `Retry-After` value | The catalog's `retry_after_s` when a copy is running, else a fixed 10 s |
| Engine profile settings | The list per engine kind, each with its range, and how each optional one (draft, GPU layers) becomes command arguments without free text |
| `/v1/models` | The engine-neutral OpenAI list plus one extra object per model: kind, loaded or not, on the serving tier or not |
| Readiness and running requests | Readiness from the engine's health endpoint; running requests counted by Berth itself, never asked of the engine |
| Key files | Re-read when they change, without a restart |
| Child processes | Stopped when Berth stops; found and stopped at start if a crash left any |

## Unverified

Everything. In particular, taken from documentation and source reading only, not from a run:

- oMLX's load, unload and reload endpoints and what it reports while a model loads.
- How `llama-server` reports that it is ready and how many requests it is running.
- The overhead factor per engine: how much memory a model uses beyond its file size, with its context.
- The LLM gateway's timeouts against the hold limit, and what it does with a `503` and `Retry-After` (its source suggests any status of 400 or above triggers its fallback).
- oMLX's own loading, eviction, idle and pinning behaviour, how to keep it from acting beside Berth, and the catalog agent's rescan unloading its models ([design.md](design.md), "Engines that manage themselves").
- Process handling under the macOS service manager: children stopped when Berth stops, and no orphan instance after a crash.

## Open questions

- Measured memory in place of the declared estimate.
- Whether a workload may name a second artifact to fall back to while the first is made ready.
- LM Studio and other engines.

## What changed

| Date | Change |
|---|---|
| 2026-12-19 | After an independent read of the repository: clarified which engine is chosen and by whom, shared loads, the memory pool, loading while the catalog is down (paths in the inventory), the separate hook listener and its token, and self-managing engines. Added "Step 1 settles". |
| 2026-12-19 | Research from the design session and ModelHarbor's earlier serving design copied into [research/](research/). `AGENTS.md` now describes the two related repositories. |
| 2026-12-19 | Repository created with the design, the draft hook contract and a Python skeleton. |

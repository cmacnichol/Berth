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

## Unverified

Everything. In particular, taken from documentation and source reading only, not from a run:

- oMLX's load, unload and reload endpoints and what it reports while a model loads.
- How `llama-server` reports that it is ready and how many requests it is running.
- The overhead factor per engine: how much memory a model uses beyond its file size, with its context.
- The LLM gateway's timeouts against the hold limit, and what it does with a `503` and `Retry-After`.
- Process handling under the macOS service manager: children stopped when Berth stops, and no orphan instance after a crash.

## Open questions

- Measured memory in place of the declared estimate.
- Whether a workload may name a second artifact to fall back to while the first is made ready.
- LM Studio and other engines.

## What changed

| Date | Change |
|---|---|
| 2026-12-19 | Repository created with the design, the draft hook contract and a Python skeleton. |

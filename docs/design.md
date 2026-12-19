# Design

Decided in a design session on 2026-12-18 and 2026-12-19. Nothing here is built or tested yet; [plan.md](plan.md) holds the build order.

## Why Berth exists

The inference host runs several engines that share one machine's memory. Some load models themselves (oMLX); some serve one model per process (`llama-server`). Something has to sit in front of them, load the model a request names, hold the request until it answers, and unload another model when memory runs out.

llama-swap does this for engines it starts from a command. It cannot hold a request in front of an engine it did not start, it has no memory budget across engines, and it has no call-out before a load, so a catalog cannot be asked to bring the files first. A survey of other projects (2026-12-18, from their documentation) found none that combines a memory budget across self-loading engines with a call-out to a catalog before a load.

The catalog (ModelHarbor) stays a model and storage manager. Berth is a separate project because it sits on the path of every request: it must keep serving when the catalog is down, restart in a second, and change rarely.

## Request flow

1. A request arrives with a `model` name. Berth reads that field and nothing else.
2. **Loaded**: the request is forwarded and the answer streamed back unbuffered. No hook is called.
3. **Not loaded, files on the serving tier**: Berth calls prepare (it answers at once with the paths), evicts idle models if the budget needs it, loads the model and forwards the request. When the catalog does not answer, Berth uses the paths in its last inventory instead.
4. **Files not on the serving tier**: prepare starts the copy and reports progress. Berth holds the request up to the hold limit.
5. **Hold limit passed**: `503` with `Retry-After` and an OpenAI-style error saying the model is being made ready. The copy or load carries on, and a later request finds it done. A load may therefore take longer than the hold limit: the engine's start timeout is separate.
6. **Refused**: the catalog will not make the model ready. The client gets an error with the catalog's reason.

```mermaid
flowchart TD
    C[Client] --> G[LLM gateway]
    G --> B{Berth: is the model loaded?}
    C -. embeddings, rerank .-> B
    B -- yes --> E[Engine instance]
    B -- no --> P[Prepare: ask the catalog]
    P -- files ready --> M[Evict idle models if needed, then load]
    P -- copy running --> H{Inside the hold limit?}
    P -- refused --> R[Error with the reason]
    H -- yes --> P
    H -- no --> S[503 with Retry-After]
    M --> E
    E --> A[Answer streamed back]
```

## Decisions

| Topic | Decision | Why |
|---|---|---|
| Ownership | Berth owns every engine it fronts: nothing else sends it requests or loads and unloads its models. llama-swap is not used behind it | One owner per process and one place that decides what is in memory. See "Engines that manage themselves" below |
| Engines in the first release | `llama-server` (one process per model), built in step 1, and oMLX (load and unload through its API), built in step 3. LM Studio, Splash and others later | These two cover both engine kinds |
| Which engine | The catalog decides and the inventory names one engine per name. Berth does not choose between engines; it routes to the one named and rejects a name whose engine it does not have | The catalog knows formats and the user's preference; Berth knows only its host config |
| Shared loads | A load is one artifact on one engine with one engine profile. Two names with the same three share one load. Names that differ in a load setting are separate loads and both count against memory | A workload and its alias should not load the model twice |
| Engine processes | A multi-model engine's process stays with the service manager; Berth attaches and only loads and unloads. Berth starts and stops the instances of a one-model engine as its own children | One owner per process |
| What clients see | The LLM gateway lists workloads only. Berth's own endpoint lists workloads and aliases, with loaded state | Clients keep stable names; an operator can try any artifact |
| Request by alias | Uses the artifact's default engine and default engine profile from the catalog. A workload starts from them and overrides what it needs | Engine choice order: workload, model default, host default |
| Engine profile | Named settings from a fixed list per engine kind (context length, parallel requests, draft model, GPU layers, idle unload time, resident). Berth validates every value. The command template is in the host config | Nobody can send an executable command or free-text arguments |
| Endpoints | Chat, completions and responses pass through; embeddings and rerank too. Chat normally comes through the LLM gateway; embeddings and rerank may come straight to Berth | Some gateways have no embeddings or rerank route |
| Keys | Inference keys and a separate admin key, read from files and checked from step 1. The admin key guards Berth's operator endpoints on the client address (state and a manual unload). The catalog does not use either: it has its own token on the hook listener | Direct clients exist from the first release |
| Hooks | A generic HTTP contract ([hook-contract.md](hook-contract.md)). ModelHarbor's host agent is the only implementation built. A static inventory file works with no catalog | Berth is usable alone and testable without a catalog |
| Who answers the hooks | The catalog's agent on the same host, over loopback | No network dependency for a local decision; nothing new connects in to the catalog service |
| Memory | A declared budget. A load's size = the file bytes of the artifact and its dependencies, from the inventory, × the engine's overhead factor. The factor stands in for context memory until it is measured. A multi-model engine gets a fixed pool: it is part of the budget, reserved whether or not it is full, and that engine's models are evicted only against each other. Measured memory may replace the estimate later | Simple, predictable, and the catalog already knows the sizes |
| Eviction | Least recently used idle model first. Never a resident model. Never a model with a request in flight: the new request waits inside the hold | An answer in progress is never cut off |
| Idle unload | Per engine profile, default 15 minutes; resident means never | Unloading from memory is Berth's decision; removing files from the serving tier is the catalog's, on a longer clock |
| Hold limit | Default 120 s, set per deployment. Then `503` with `Retry-After` | Engine starts and loads fit; a large copy does not, and the client gets a clear error instead of a timeout |
| Parallel requests | Up to the engine profile's number are forwarded; the rest queue in arrival order inside the hold. No client priorities | Enough for one host with a handful of clients |
| Catalog down | Berth keeps its last inventory on disk. The inventory carries the file paths of every model on the serving tier, so any of them can still be loaded and unloaded without a prepare call. A model that needs a copy gets `503` | Inference survives a catalog outage |
| State | Berth reports loaded models, instances, requests in flight and last request time per model. The catalog's agent reads it | The catalog's in-use guard and idle rule need it |
| Release | The catalog may ask Berth to unload one model, only as part of an action its user started. Refused while a request is in flight and for a resident model | An update or removal should not wait for the idle unload |
| More than one host | One Berth per inference host; the contract names the host. Nothing here chooses between hosts | That is the LLM gateway's job |
| Listening | One address on the LAN for clients. A second listener on loopback for the catalog's calls (state, release). Engines listen on loopback only | One firewall rule; no client reaches an engine or a hook directly |
| Platform | Built for macOS on Apple silicon, where the inference host is. It must also run on Linux and Windows against `llama-server` or a fake engine, for development and tests | The engines that matter are on the Mac; the work is not |
| User interface | None. JSON endpoints, shown by the catalog's own pages | Less to build and secure |
| Language | Python 3.12, `uv`, `ruff`, `pytest` | Same toolchain as the catalog; one host with a few streams does not need more |
| Bodies | Request and response bodies are never stored or logged | Prompts are private |

## Engines that manage themselves

A multi-model engine such as oMLX has behaviour of its own that overlaps with Berth: it loads a model when a request names it, and may have its own least-recently-used eviction, memory guard, idle timeout and pinning (from its documentation; see [research](research/modelharbor-earlier-serving-design.md)). The catalog's agent also asks oMLX to rescan its model folder, which was seen to unload its models. Berth's ownership rule needs all of this settled in step 3 and none of it is yet:

- Berth is the engine's only client, and loads explicitly before forwarding, so the engine never loads on its own.
- The engine's own eviction and idle settings are turned off, or set so they cannot fire inside the pool Berth gives it.
- The catalog's rescan goes through Berth, or waits until Berth reports nothing loaded in that engine.

## What the LLM gateway does with Berth's answers

From reading the gateway's source, not from a run: it treats any status of 400 or above from Berth as a failure and may answer from a fallback route, and it gives up on a stream that sends nothing for 15 seconds by default. So a `503` may never reach the client as written, and a held request needs the gateway's timeouts raised above the hold limit. Both are in [plan.md](plan.md) as unverified.

## Considered and not chosen

- **Build this into the catalog's host agent.** The agent does long file jobs and is updated often; the request path should be neither. A catalog outage would then also be an inference outage.
- **Keep llama-swap and add an agent in front of self-loading engines.** Two things would decide what is in memory, with no shared budget, and a config reload unloads running models.
- **Let the catalog start engines.** Start, health and eviction belong to the same component as the hold, or a request waits on a round trip to another service.
- **Go.** A single binary and simpler process handling, against a second toolchain.

## Host config (sketch)

See [config/berth.example.yml](../config/berth.example.yml). The host config is installed with the host, not edited through the catalog: it holds the listen address, key files, the memory budget and each engine's kind, endpoint, command template, allowed settings and overhead factor.

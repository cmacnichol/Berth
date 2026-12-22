# Design

Decided in a design session on 2026-12-18 and 2026-12-19. On 2026-12-21 Berth became usable without a catalog and the owner of workloads (see "Who owns what"). Nothing here is built or tested yet; [plan.md](plan.md) holds the build order.

## Why Berth exists

The inference host runs several engines that share one machine's memory. Some load models themselves (oMLX); some serve one model per process (`llama-server`). Something has to sit in front of them, load the model a request names, hold the request until it answers, and unload another model when memory runs out.

llama-swap does this for engines it starts from a command. It cannot hold a request in front of an engine it did not start, it has no memory budget across engines, and it has no call-out before a load, so a catalog cannot be asked to bring the files first. A survey of other projects (2026-12-18, from their documentation) found none that combines a memory budget across self-loading engines with a call-out to a catalog before a load.

The catalog (ModelHarbor) stays a model and storage manager. Berth is a separate project because it sits on the path of every request: it must keep serving when the catalog is down, restart in a second, and change rarely.

Berth is also a product of its own: it runs with no catalog, and connecting one is a setting.

## Who owns what

**The catalog says which models exist and where their files are. Berth says how they are served.**

| Catalog, when one is connected | Berth, always |
|---|---|
| Downloads, revisions, checksums | Workloads: the names clients ask for |
| Storage tiers and copies | Engine choice, defaults and engine profiles |
| Format, size, dependencies, which drafts match | Loading, memory and eviction |
| Protecting files in use | Reporting which artifacts its workloads and loads use |

Berth works the same with and without a catalog; only the **model source** changes. It is one setting in the host config, and only one source is active:

| Model source | Where models come from | Who puts files on disk |
|---|---|---|
| `local` | Models the user registers in Berth, inside the model folders the host config names | The user |
| `catalog` | The catalog's inventory | The catalog, through prepare |

- Workloads point to an alias, so they stay when the source changes. One whose alias the new source does not have is shown as unavailable, never dropped or pointed elsewhere.
- When the catalog is down, Berth uses its last inventory. It never switches to the local source by itself: the same name could then mean another model.
- An alias names the catalog's current revision. Holding a model at one revision is done in the catalog.

## Request flow

1. A request arrives with a `model` name. Berth reads that field and nothing else.
2. **Loaded**: the request is forwarded and the answer streamed back unbuffered. No hook is called.
3. **Not loaded, files on the serving tier**: Berth resolves the name to an artifact, engine and engine profile, calls prepare (it answers at once with the paths), evicts idle models if the budget needs it, loads the model and forwards the request. When the catalog does not answer, Berth uses the paths in its last inventory instead.
4. **Files not on the serving tier**: prepare starts the copy and reports progress. Berth holds the request up to the hold limit.
5. **Hold limit passed**: `503` with `Retry-After` and an OpenAI-style error saying the model is being made ready. The copy or load carries on, and a later request finds it done. A load may therefore take longer than the hold limit: the engine's start timeout is separate.
6. **Refused**: the catalog will not make the model ready. The client gets an error with the catalog's reason.

With the local model source there is no prepare: the registered paths are used, and steps 4 and 6 do not occur.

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
| Which engine | Berth decides: the workload's engine, else the model's default in Berth, else the host config's default for the format. A name whose engine is missing or cannot serve the format is rejected with the reason | Berth knows the engines, their settings and the memory. The catalog's knowledge of what an artifact works with is a hint in the inventory |
| Shared loads | A load is one artifact on one engine with one engine profile. Two names with the same three share one load. Names that differ in a load setting are separate loads and both count against memory | A workload and its alias should not load the model twice |
| Engine processes | A multi-model engine's process stays with the service manager; Berth attaches and only loads and unloads. Berth starts and stops the instances of a one-model engine as its own children | One owner per process |
| What clients see | The LLM gateway lists workloads only. Berth's own endpoint lists workloads and aliases, with loaded state | Clients keep stable names; an operator can try any artifact |
| Request by alias | Uses the model's default engine and engine profile, set in Berth. A workload starts from them and overrides what it needs | An operator can try a model before a workload points to it |
| Engine profile | Named settings from a fixed list per engine kind (context length, parallel requests, drafting on or off and which draft, GPU layers, idle unload time, resident). Berth validates every value when it is saved and again when it is used. The command template is in the host config | Nobody can send an executable command or free-text arguments |
| Endpoints | Chat, completions and responses pass through; embeddings and rerank too. Chat normally comes through the LLM gateway; embeddings and rerank may come straight to Berth | Some gateways have no embeddings or rerank route |
| Keys | Inference keys and a separate admin key, read from files and checked from step 1. The admin key guards the management API and UI on the client address. The catalog uses neither: it has its own token on the hook listener | Direct clients exist from the first release |
| Hooks | A generic HTTP contract ([hook-contract.md](hook-contract.md)), used only with the catalog model source. ModelHarbor's host agent is the only implementation built | Berth is usable alone and testable without a catalog |
| Who answers the hooks | The catalog's agent on the same host, over loopback | No network dependency for a local decision; nothing new connects in to the catalog service |
| Memory | A declared budget. A load's size = the file bytes of the artifact and its dependencies, from the inventory, × the engine's overhead factor. The factor stands in for context memory until it is measured. A multi-model engine gets a fixed pool: it is part of the budget, reserved whether or not it is full, and that engine's models are evicted only against each other. Measured memory may replace the estimate later | Simple, predictable, and the catalog already knows the sizes |
| Eviction | Least recently used idle model first. Never a resident model. Never a model with a request in flight: the new request waits inside the hold | An answer in progress is never cut off |
| Idle unload | Per engine profile, default 15 minutes; resident means never | Unloading from memory is Berth's decision; removing files from the serving tier is the catalog's, on a longer clock |
| Hold limit | Default 120 s, set per deployment. Then `503` with `Retry-After` | Engine starts and loads fit; a large copy does not, and the client gets a clear error instead of a timeout |
| Parallel requests | Up to the engine profile's number are forwarded; the rest queue in arrival order inside the hold. No client priorities | Enough for one host with a handful of clients |
| Catalog down | Berth keeps its last inventory on disk. The inventory carries the file paths of every model on the serving tier, so any of them can still be loaded and unloaded without a prepare call, and workloads can still be edited. A model that needs a copy gets `503` | Inference survives a catalog outage |
| State | Berth reports every workload with the artifact and draft it uses, models loaded and loading, instances, requests in flight and last request time per model. The catalog's agent reads it | The catalog's in-use guard and idle rule need it, and it has no other record of workloads |
| Release | The catalog may ask Berth to unload one model, only as part of an action its user started. Refused while the model is loading, while a request is in flight and for a resident model | An update or removal should not wait for the idle unload |
| More than one host | One Berth per inference host, each owning its workloads. See "More than one inference host" | Choosing between hosts is the LLM gateway's job |
| Listening | One address on the LAN for clients. A second listener on loopback for the catalog's calls (state, release). Engines listen on loopback only | One firewall rule; no client reaches an engine or a hook directly |
| Platform | Built for macOS on Apple silicon, where the inference host is. It must also run on Linux and Windows against `llama-server` or a fake engine, for development and tests | The engines that matter are on the Mac; the work is not |
| User interface | A small web UI over the management API. See "Workloads, the management API and the UI" | A standalone Berth needs a way to edit workloads other than a file |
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
- **Let the catalog own workloads** (decided on 2026-12-19, reversed on 2026-12-21). It does not know the host's engines, allowed settings or memory, so it would edit settings only Berth can check; workloads could not change while it is down; and a standalone Berth needs an editor anyway. What the catalog needs is to know which artifacts workloads use, and state tells it.
- **Let the owner of workloads depend on the mode**, or keep both sides in sync. Two editors, or two copies that can disagree.
- **Merge Berth into the catalog.** One install and one database, but inference would stop with the catalog's agent, and Berth could not be used alone.
- **A new central service for several hosts.** Another service to run and back up, for what one Berth's UI can do through the others' APIs.
- **Go.** A single binary and simpler process handling, against a second toolchain.

## Workloads, the management API and the UI

- **A workload** holds a name, an alias and, optionally, an engine and engine profile settings. What it leaves out comes from the model's defaults in Berth, then the host's.
- **Changing a workload** affects new requests only. Requests in flight or queued finish on the load they were given; the old load then goes idle and is unloaded like any other.
- **A name** that is both a workload and an alias means the workload. Berth refuses to create a workload with the name of an alias it knows.
- **Stored on the host** in Berth's data folder, which is the only record of workloads and needs a backup.

Rules that keep a hosts view cheap to add later:

1. The UI uses only the management API. There are no private routes.
2. Every Berth reports its host name and API version.
3. Workloads, model defaults and registered models can be exported and imported. This is also the backup.
4. Every edit carries the version it was based on. A stale edit is refused and shown the newer version.

**What the UI does**: shows loads, memory, requests in flight and rejected names with reasons; unloads a model; registers models (local source); edits workloads and model defaults. **What it does not do**: downloads, chat, logs, charts, or anything in the host config. Engine commands, addresses and key files are never shown or edited there.

**Security**: the management API and UI need the admin key. The browser session that signing in creates is protected against cross-site requests. The UI can be turned off in the host config.

**Files, with the local source**: Berth lists folder and file names and reads file sizes, inside the model folders in the host config and nowhere else, following no link out of them. It never opens a model file or changes one.

## More than one inference host

Each host runs its own Berth with its own workloads, because the same workload name usually needs a different model, engine and settings on each machine. Clients use one name, and the LLM gateway chooses the host.

A later **hosts view** lets one Berth's UI manage the others: it calls their management APIs with their admin keys. An edit goes straight to the Berth that owns it, so there is no shared database and no sync, and every host works when the others are down. Until then, use each host's UI, with export and import.

## Host config (sketch)

See [config/berth.example.yml](../config/berth.example.yml). The host config is installed with the host, and edited neither in Berth's UI nor through the catalog: it holds the listen address, key files, the memory budget, the model source, the default engine per format, and each engine's kind, endpoint, command template, allowed settings and overhead factor.

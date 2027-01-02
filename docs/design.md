# Design

Decided in a design session on 2026-12-18 and 2026-12-19. On 2026-12-21 Berth became usable without a catalog and the owner of workloads (see "Who owns what"). Built so far is the front door with both model sources, `llama-server`, `mlx-serve` and oMLX, the management API, the web UI and all four hooks: see "The catalog source", "Transport", "How Berth answers", "How loads are scheduled", "Engine instances", "Engines that manage themselves", "How the management API works" and "How the web UI works". [plan.md](plan.md) holds the build order.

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

1. A request arrives with a `model` name. Berth reads that field and nothing else. When it forwards the request it puts the name the engine knows in that field, and changes nothing else.
2. **Loaded**: the request is forwarded and the answer streamed back unbuffered. No hook is called.
3. **Not loaded, files on the serving tier**: Berth resolves the name to an artifact, engine and engine profile, calls prepare (it answers at once with the paths), evicts idle models if the budget needs it, loads the model and forwards the request. When the catalog does not answer, Berth uses the paths in its last inventory instead ("The catalog source").
4. **Files not on the serving tier**: the catalog makes them ready, and prepare reports progress. Berth holds the request up to the hold limit.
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
    P -- still preparing --> H{Inside the hold limit?}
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
| Engines in the first release | `llama-server` (one process per model), built in step 1, and oMLX (load and unload through its API), built in step 3. `mlx-serve` (one process per model) was added on 2026-12-23. Splash (issue 111) and Basalt (issue 89) come in the release candidate `v1.0.0rc1` (owner, 2026-12-27). Both are built (one process per model) and have run with fake engines only. LM Studio will not be one (owner, 2026-12-25) | These two cover both engine kinds. The engines here cover GGUF and MLX, so LM Studio would add none that Berth cannot serve |
| Which engine | Berth decides: the workload's engine, else the model's default in Berth, else an engine of a type the user suggested in the catalog, else the host config's default for the format. The rules are in "Which engine" below. A name whose engine is missing or cannot serve the format is rejected with the reason | Berth knows the engines, their settings and the memory. The catalog's knowledge of what an artifact works with is a hint in the inventory |
| Engine type | An engine gives its `type`, by the names in the [hook contract](hook-contract.md), and the kind follows from it: `llama-server`, `mlx-serve` and `basalt` are one-model, `omlx` multi-model | The type decides the settings and the command options, and matches the catalog's `engines` hints. A separate `kind` could contradict it |
| Inherited settings | A setting a model default gives is refused, not dropped or lowered, when the workload's engine does not allow it or cannot take the value | A model would otherwise run with other settings than the ones shown |
| Problems at start | A file Berth cannot read or understand, a missing key file, or resident models that do not fit together stop it. A name that cannot be served is rejected with the reason and the others are served | One bad workload, or one deleted model file, must not take the whole host down at the next restart |
| Shared loads | A load is one artifact on one engine with one set of **load settings**: the settings the engine is given when it loads the model (task, context length, draft, GPU layers, engine options, and parallel requests on `llama-server`). On oMLX the engine options that it can use for each request, the **request settings**, are none ("Request settings on oMLX"). Names that agree on all three share one load. Idle unload time and `keep_loaded` are not load settings: a shared load has the strongest `keep_loaded` of its names, and the longest idle time. Where Berth itself applies the parallel limit, and for `memory_gb`, the highest value among the names counts. Names that differ in a load setting are separate loads and both count against memory | A workload and its alias should not load the model twice, and neither should two workloads that differ only in idle time |
| Same model twice on a multi-model engine | Two loads of one model that differ in a load setting cannot be in memory together there. Berth switches between them when the loaded one is idle, or drains it under the rule below. The UI warns when such a workload is saved, and the save is refused when the other load is resident | oMLX has one entry, with one set of settings, for each model folder (see "What oMLX does") |
| Engine processes | A multi-model engine's process stays with the service manager; Berth attaches and only loads and unloads. Berth starts and stops the instances of a one-model engine as its own children | One owner per process |
| What clients see | The LLM gateway lists workloads only. Berth's own endpoint lists workloads and aliases, with loaded state | Clients keep stable names; an operator can try any artifact |
| Request by alias | Uses the model's default engine and engine profile, set in Berth. A workload starts from them and overrides what it needs | An operator can try a model before a workload points to it |
| Engine profile | Named settings from a fixed list per engine kind (task, context length, parallel requests, drafting on or off and which draft, GPU layers, idle unload time, whether it is kept loaded, memory size), and options of the engine's own from its support profile (see "Engine options"). Berth validates every value when it is saved and again when it is used. The host config gives the program of an engine that Berth starts, and no command. The list and the arguments each setting becomes are in [configuration.md](configuration.md) | Nobody can send an executable command |
| Task | An engine profile setting: `chat` (the default), `embeddings` or `rerank`, set in Berth. A request to an endpoint of another task gets `400` with the reason | `llama-server` needs a different start option for each (see "What `llama-server` does"), and the catalog's inventory does not say what a model is for |
| Context length | What one request gets. Berth works out the total the engine needs from it and the parallel requests. When nobody set one, it is the supported length ("The supported context length") or the engine's default. The engine's maximum is optional, and only limits what Berth chooses | Raising the parallel requests must not shrink anyone's context, and an engine left to choose may take the model's full length and far more memory than estimated |
| Endpoints | Chat, completions and responses pass through; embeddings and rerank too. Anthropic's `/v1/messages` is not in the first release: the LLM gateway converts it. Chat normally comes through the LLM gateway; embeddings and rerank may come straight to Berth | Some gateways have no embeddings or rerank route |
| The `model` field | Replaced in the request with the name the engine knows, and in the answer with the name the client asked for ("The model's name in an answer"); every other byte of both is forwarded as it is. The request's `Content-Type` is always `application/json`. `llama-server` is started with `--alias`, so that it does not report its file path as the model's name | An engine such as oMLX answers only to its own names for a model, and some clients treat another name in the answer than the one they sent as an error |
| Keys | Inference keys and a separate admin key, checked from step 1. The admin key is read from a file, and Berth keeps the others itself ("Keys that Berth keeps"). The admin key guards the management API and UI on the client address. The catalog uses neither: it has its own token on the hook listener | Direct clients exist from the first release |
| Hooks | A generic HTTP contract ([hook-contract.md](hook-contract.md)), used only with the catalog model source. ModelHarbor's host agent is the only implementation built | Berth is usable alone and testable without a catalog |
| Who answers the hooks | The catalog's agent on the same host, over loopback | No network dependency for a local decision; nothing new connects in to the catalog service |
| Memory | A declared budget. A load's size = the file bytes of the artifact and its dependencies, from the inventory, × the engine's overhead factor, + a fixed amount for the load that the engine may have (see "The fixed part of a load's size"), + the prompt cache of a chat load on `llama-server` (see "The prompt cache of `llama-server`"). That is the least a load counts as: what its requests take beyond it is estimated, measured and reserved too (see "Counting what a load uses"). An engine profile may state `memory_gb` instead, which replaces the estimate for the whole load, draft included, with no overhead added. A value below the size of the files is refused. The management API and UI show whether a size is stated or estimated. `llama-server` is started with `--fit off`: by default it changes unset options to fit the memory it finds, which would hide a wrong budget. A multi-model engine gets a fixed pool: it is part of the budget, reserved whether or not it is full, and for room in the budget that engine's models are evicted only against each other. When the host config gives it a maximum in place of the pool, it shares the budget with the other engines (see "Sharing the budget with oMLX"). What the models really take is shown beside it (see "Measured memory"). A load can also be held back until the host has enough free memory (see "Free memory") | Simple, predictable, and the catalog already knows the sizes |
| Eviction | Least recently used idle model first, and those kept loaded when possible after all others. Never a resident model. Never a model with a request in flight: the new request waits inside the hold | An answer in progress is never cut off |
| Waiting for a busy model | Memory is given in the order in which requests came, across all models (owner, 2026-12-31, built on 2027-01-01). When one needs room that only busy models can give, Berth **drains** one at once that would make room, least recently used first: what came before still goes on there, later requests for it queue, and once the running ones are done it is unloaded and the waiting model loads. Nothing that came later takes memory that it needs meanwhile. A resident model is never drained for room. See "One order for memory" | Until then a drain began after 30 s, and later requests could take the memory. Two models that do not fit together and are used in turns are now loaded again each time, which the owner decided: whoever came first is served first |
| A second model for a workload | None. A workload names one model, and its requests wait for that one or get an error (owner, 2026-12-25). Not chosen: answering with another model while the first is made ready | The client would get another model without knowing it. Whoever wants that sets a fallback on the LLM gateway's route, which is used when Berth answers with an error |
| Resident | Loaded when Berth starts and when the mark is set, without waiting for a request. The mark is refused when the resident models together would not fit the budget, their pool or their engine's maximum. If the load at start fails, the reason is shown and the next request tries again; while the catalog is still making the files ready, Berth waits for them. What the resident models take is not available to others, so the UI lists the workloads a new mark would make unavailable and asks before saving it. Unloading by hand is allowed and lasts until the next request or a restart, or, during a reservation, until that is over. When the alias has moved to a newer revision, the UI says so and offers **Reload**; Berth never reloads by itself | The point of the mark is that the first request does not wait |
| Unload and Reload by hand | A busy model, resident or not, is drained: running answers finish, new requests queue, then it is unloaded, or loaded again on the alias's current revision. The UI shows how many requests it waits for and offers Cancel. After an unload, queued requests load the model again | The user asked for it, and an answer in progress is still never cut off. The catalog's release is refused instead, because the catalog can ask again |
| Stop a request by hand | One running request at a time, after a question on the page. For the engine and the place in the load it is the same as when the client leaves: see "A dropped request". **Not included**: a limit on how long a request may run, stopping all requests of a load, an unload that does not wait, and stopping a request in the queue | A request that hangs, or that nobody needs, can hold up an unload or the queue for a long time. This is the only way in which the user cuts an answer off while Berth goes on |
| Load by hand | `POST loads` loads a model without a request, and makes room exactly as a request does: idle models are evicted, and busy ones drained at once. Nobody waits for it, so the hold limit does not apply and there is no other one. **Cancel** takes it back until the load has started. The model is not resident: it is unloaded after its idle time, also when no request ever came. Decided by the owner on 2026-12-24. Not chosen: evicting idle models only, which could leave the load waiting for good behind steady traffic; and a time limit of its own, because Cancel is there and the load is shown while it waits | A model can be got ready before it is needed, and its load be timed, without a request whose answer nobody wants |
| Kept loaded when possible | `keep_loaded: when_possible`, decided by the owner on 2026-12-29 and 2027-01-01 (issue 193). One setting with three values in place of `resident`, which is `always` now. The model is loaded at the start, has no idle unload, is the last to be evicted, and comes back by itself into room that is there. Not chosen: a second setting beside `resident`, which allows a combination without a meaning; and a long idle unload time, which neither loads the model at the start nor brings it back. The rules are under "Models that are kept loaded when possible" | `always` takes its memory from all others, so that some workloads cannot be served at all |
| Idle unload | Per engine profile, default 15 minutes; never for a model that is kept loaded | Unloading from memory is Berth's decision; removing files from the serving tier is the catalog's, on a longer clock |
| Hold limit | Default 120 s, set per deployment. Then `503` with `Retry-After` | Engine starts and loads fit; a large copy does not, and the client gets a clear error instead of a timeout |
| Parallel requests | Berth counts and limits them itself, on every engine kind. Up to the engine profile's number are forwarded; the rest queue in arrival order inside the hold. No client priorities | Enough for one host with a handful of clients |
| A dropped request | When a client leaves an answer that is not streamed, its place stays taken until the engine reports it has stopped working on it. Until then it counts as in flight, for the queue, for eviction and for unloading. This is the one case where Berth asks the engine what it is running; for `llama-server` that is `GET /slots`, for `mlx-serve` its count of running requests. That count leaves embeddings out, so for these Berth waits for the answer itself (see "What `mlx-serve` does") | `llama-server` generates the whole answer anyway. Freeing the place at once would make the next request wait inside the engine, where Berth cannot see it, and make a busy model look idle |
| Catalog down | Berth keeps its last inventory on disk. The inventory carries the file paths of every model on the serving tier, so any of them can still be loaded and unloaded without a prepare call, and workloads can still be edited. A model that needs a copy gets `503` | Inference survives a catalog outage |
| Models and workloads file | One JSON file in the data folder, replaced atomically. Written by hand in step 1. From step 2 only Berth writes it, and edits made elsewhere go in through import | A person can read and write it, a copy is a backup, and there are few enough entries that a database adds nothing |
| State | Berth reports every workload with the artifact and draft it uses, models loaded and loading, instances, requests in flight and last request time per model. The catalog's agent reads it | The catalog's in-use guard and idle rule need it, and it has no other record of workloads |
| Release | The catalog may ask Berth to unload one model, only as part of an action its user started. It also sends a release each time before it removes or replaces a model's files on the serving tier, automatic changes included, once it has read that nothing of that alias is loaded (the owner decided this on 2026-12-23). Refused while the model is loading, while a request is in flight and for a resident model | An update or removal should not wait for the idle unload. The second use is not meant to unload anything: after it, Berth does not fall back to the paths it kept for files that are about to change |
| More than one host | One Berth per inference host, each owning its workloads. See "More than one inference host" | Choosing between hosts is the LLM gateway's job |
| Listening | One address on the LAN for clients, the management API and the UI. The host is on an internal network, and browsers reach the UI through an internal reverse proxy that provides HTTPS. The LLM gateway and other model clients connect to Berth directly, so a long stream does not depend on the proxy's timeouts. The settings name the trusted proxy and the public URL, which the UI's session cookie and cross-site check need. A second listener on loopback for the catalog's calls (state, release). Engines listen on loopback only | One firewall rule; no client reaches an engine or a hook directly |
| Platform | Built for macOS on Apple silicon, where the inference host is. It must also run on Linux and Windows against `llama-server` or a fake engine, for development and tests | The engines that matter are on the Mac; the work is not |
| User interface | A small web UI over the management API. See "Workloads, the management API and the UI" | A standalone Berth needs a way to edit workloads other than a file |
| Language | Python 3.12, `uv`, `ruff`, `pytest` | Same toolchain as the catalog; one host with a few streams does not need more |
| Bodies | Berth never stores or logs request and response bodies. Engines have rules of their own: oMLX keeps some without being asked, and Splash's persistent prompt cache, on by default, keeps prompts and replies ([configuration.md](configuration.md), "What engines keep of requests") | Prompts are private, and the operator may still decide otherwise for a model. The owner decided on 2026-12-26 to ask the oMLX project for a setting, and that Berth only documents it until then: that stops the files where they are written, also for clients that call oMLX directly. Not chosen: **a warning in state**, which nobody could clear while oMLX has no setting; **refusing a request without `store: false`**, because clients that cannot send it would stop working; **putting it into the request**, because a client that continues an answer would get a `404`. The last two also read or change more of a request than `model`. What Berth reads of an answer is in "Usage totals" |
| HTTP library | `aiohttp`, as server and client | See "Transport" |

### The fixed part of a load's size

Decided by the owner on 2026-12-23 (issue 37): each engine may have an `overhead_gb`, which is added once to the estimate of each load. The formula is in [configuration.md](configuration.md), "Memory".

**Why.** On oMLX a small model took far more than its files times the factor. These are the four models measured there ("What oMLX does"), with the example's factor of 1.15 and 1.2 GB. The sizes of the files are worked out from Berth's estimates at the time, so they are rounded:

| Model | Files | Measured | Above the files | Factor alone | With 1.2 GB |
|---|---|---|---|---|---|
| Embeddings, 0.6B | 1.21 GB | 2.38 GB | 1.17 GB | 1.39 GB | 2.59 GB |
| Chat, 4-bit | 20.5 GB | 21.3 GB | 0.8 GB | 23.6 GB | 24.8 GB |
| Chat, 8-bit | 28.0 GB | 28.7 GB | 0.7 GB | 32.2 GB | 33.4 GB |
| Chat, 8-bit, with a DFlash draft | 60.4 GB | 60.8 GB | 0.4 GB | 69.5 GB | 70.7 GB |

What a load takes above its files does not grow with them here, so an amount fits better than a factor.

- **The factor stays, so large oMLX models are now estimated even higher than before.** How much context was in use is not recorded, and the factor stands in for context memory. It is looked at again once sizes with a long context are measured (issue 28).
- **The value rests on four models, one version of oMLX and one host.** It is 0 unless the host config sets it. Nothing was measured for `llama-server`, so the example leaves it out there.
- **For `mlx-serve` the example has a factor of 1.1 and 5 GB since 2026-12-25.** With three chat models the engine took up to 2.8, 5.1 and 5.7 GB above files of 1.0, 3.6 and 15.6 GB, with two prompts of about 27,000 tokens at once and a prefix cache of 2 GB. The 1.2 and 4 GB of before were too low for the middle one, and far too high for a large one. It holds for prompts of that length: longer ones take more ("Measured memory", issue 112).

Not chosen: **a factor per task**. The one embedding model measured is also the only small one, so nothing shows that the task makes the difference, and a factor that covers it, about 2, would be far too high for a large one. **Measured memory** in place of the estimate: see "Measured memory".

### Tables that `llama-server` reads when it needs them

Built on 2027-01-01 (issue 227). Some models have a per-layer embedding table of many gigabytes, of which a token needs a few kilobytes. Newer versions of `llama-server` leave it in the mapped file. Counted in full, such a model would look too large for a host that it fits on. The conditions for the operator are in [configuration.md](configuration.md), "Memory", and the catalog's field `on_demand_bytes` in [hook-contract.md](hook-contract.md).

Read in llama.cpp's source, at v0.6.0, v0.7.0 and v1.3.0, and not run:

- **v0.7.0 is build 11669**, commit 620d2225c. The history has no branches, so a build number of at least that is enough. `--version` prints the build number, and Berth keeps it as `b13368-7b923e60a`. Before v0.7.0 all of the table was in memory on macOS.
- **`--lazy-mode` is `auto`, `on` or `off`.** With `auto`, the default, only tables of more than 4 GiB of the architectures `qwen4exp`, `gemma4`, `deepseek41` and `hy_v4_flash` are read this way, and none when a device cannot use mapped files. Metal and separate graphics cards can. Integrated ones with CUDA or Vulkan cannot, nor can OpenCL and Hexagon.
- **With `load-mode` `mmap+mlock` the table is locked in memory.** With `auto`, `none`, `mmap`, `mlock` and `dio` it is mapped and not locked.

| Question | Choice | Why |
|---|---|---|
| In doubt | The table counts in full | Too much reserved costs room. Too little can make the host run out of memory |
| `auto` on Linux and Windows | Doubt | Berth does not know whether the graphics card is integrated |
| How the size changes | The bytes are taken off the files before `overhead_factor`, and so off the lowest `memory_gb` | The factor stands for memory that grows with what is held there |
| The parts | The model's own file, its table in a file of its own (`ple`), and both of a draft | The engine treats them alike |
| A version that becomes known or changes | The sizes are worked out again, as after a new inventory | Berth asks the programs only once it runs, and a program can be replaced meanwhile. While a version is not known, as during an update of the engine, the full size counts again, and idle models can go for that |
| An edit that gives an engine another program | The full size until that program has said its version | The old version says nothing of it |
| Pages that were read | They count once measured, as growth of the process | They are file pages. Free memory leaves out what the engines have mapped ("File pages on macOS"), and what a load may still take is its reserved size less the measured one, which has the same pages. So they count once in each. They are on the high side: the system could take them back |

Not run with a real model: none with such a table is on the inference host, and ModelHarbor's field has not been seen from a real one.
### The prompt cache of `llama-server`

Decided by the owner on 2026-12-23: the host config's command had to limit this cache with `--cache-ram`, and Berth adds that limit to the estimate of each chat load. The rules are in [configuration.md](configuration.md), "The prompt cache of `llama-server`".

**Since the support profile** (issue 158) there is no command: `cache-ram` is an option, and Berth always gives `--cache-ram`, 2048 MiB when nobody gives the option. The engine's own default of 8192 MiB would keep models from fitting, and 0 would end the reuse of earlier conversations without a word; 2048 is a guess in between, the size of the prefix cache of `mlx-serve`. What follows about requiring the option is how it was before.

**Why.** Without the option each engine instance may take 8 GiB that Berth did not count. With both rules the limit and the count are one number and cannot differ. The whole limit is counted from the start, although the cache grows with use: the memory has to be there when it does.

- **It broke existing host configs**: until the support profile, Berth did not start until the option was in the command.
- Not chosen: **documenting it only**, with an `overhead_gb` that covers it, as for `mlx-serve`. A config without the option would stay under-counted. **Requiring it without counting it**: the operator would have to keep two numbers in step. **Counting 8 GiB when it is missing**: models would stop fitting, without the config saying why.
- **Embeddings and rerank get `--cache-ram 0`** from Berth. The cache is of no use to them, and before 2026-10-15 they fill it.
- **Context checkpoints are not counted.** `--ctx-checkpoints` limits their number, not their size, which depends on the model, and Berth does not look into the file.

**Read** on 2026-12-23 in llama.cpp's source (commit 1d113fe07, and the commits named):

| Question | Answer |
|---|---|
| Since when | d00cbea63c, 2025-10-09, with 8192 MiB as the default |
| Is the limit strict? | Since 6c487e2f7, 2026-07-07. Older entries make room before a new one is stored, and one above the limit is not stored. Before, one entry always stayed, whatever its size |
| What fills it | A slot's conversation is copied when a request with another prompt takes the slot. With `--cache-idle-slots`, on by default, every idle slot is copied when a request starts. That fills it sooner and adds nothing above the limit |
| Embeddings and rerank | They filled it for nothing until 2639a3b4e, 2026-10-15 |
| Checkpoints | Up to 32 for each slot (`--ctx-checkpoints`), only for models with a sliding window and recurrent or hybrid ones. Those of a stored conversation count towards the limit. Those of a slot do not |
| macOS | Memory of entries that were removed stayed with the process until llama.cpp's pull request 34106, 2026-12-08. An older build can go above the limit there |

**Measured** on the same day on Windows 11 with LM Studio's ROCm build of llama.cpp b12973, without Berth and with the model on the graphics card. The numbers are how much the private memory of the process had grown since it was ready, in MiB:

| Run | After each request |
|---|---|
| Ten different prompts of 4000 tokens, one slot, the default limit | 158, 393, 629, 864, 1099, 1334, 1569, 1819, 2054, 2289 |
| The same with `--cache-ram 1024` | 159, 394, 629, 864, then 1099 to the end |
| Six of them with `--cache-ram 0` | 160 each time |
| Six of them with `--cache-ram 100`, less than one prompt takes | 157, then 158 |
| Two slots, each with a prompt of its own, repeated | 157, 394, then 630 to the end |
| The same with `--no-cache-idle-slots` | 158, 161, then 162 to the end |
| A model with a sliding window (gemma2, 9B), `--cache-ram 0`, one conversation that grows from 500 to 1900 tokens | 168, 364, 625, 953, 1346, 1806, 2331, 2922 |
| The same with `--ctx-checkpoints 0` as well | 80, 82, 84, 85, 85, 85, 86, 86 |

Also seen there: of a `--cache-ram` that is given twice the last counts, and `tests/test_real_llama_server.py` passes with the option in the command.

Not measured: macOS, a cache that reaches 8 GiB, one with a draft, and embeddings with a model that would fill it. The one at hand has no context to store.

### Engine options

**Support profiles** (issue 145, decided by the owner on 2026-12-27, in place of what follows): each engine type gets a list in Berth's code of the options that can be set, with the values each takes, and only those can be set. Nothing is typed freehand, so the command template goes too. `mlx-serve` and `llama-server` have one since 2026-12-27 (`src/berth/support.py`, `src/berth/mlx_serve.py`, `src/berth/llama_server.py`): the engine gives its `program` and `options`, and a profile's `options` come from the same list. oMLX has one since the same day (issue 160, `src/berth/omlx_options.py`), for a model only, because Berth does not start it.

- **One list for the engine and for a model.** Two would have to be kept alike, and what one model may be given the whole engine may too.
- **An option that the list does not have is refused with the reason**, also one that was accepted before. Nothing is dropped in silence.
- **Not offered for `mlx-serve`**: the options that write prompts to disk, `log-level debug`, and adapters (`lora`, `glp`), which a profile could give before. Offering one later is a line in the list. Other options can come from a file on the host, without support: "Engines that Berth keeps".
- **Not offered for `llama-server`**: the options that write prompts to disk (`cache-disk`, `log-prompts-dir`, which were allowed before, and `slot-save-path`), adapters, and options that take free text or a file, such as `chat-template-file` and `tensor-split`. `chat-template-kwargs`, an object of JSON that Berth can check, is offered (owner, 2026-12-28). Of the rest the list has what concerns memory, speed, drafting, chat and sampling, not every option the engine has.
- **Offered for oMLX**: the request settings, the list as before, and the load settings that switch something or give a plain limit. **Not offered**: what was blocked before, `lora-adapter`, which a profile could give before, and the 19 settings that tune `qwen35-ane-prefill`, an experimental way built on interfaces that Apple does not document. Its switch is offered.
- **What Berth has written into oMLX is put back by name**, from `omlx-settings.json`, without asking the support profile. So a setting that is no longer offered goes back too.
- **Options that exclude each other** are named in the support profile. One place may give one of them, and the most specific place decides: the workload, then the model default, then the engine. Not chosen: passing both to the engine, which takes the one Berth happens to write last.
- **A load is told apart by what its engine is given**, not by how its options are written: numbers that are equal, `false` for what nothing gives, and on a command line the engine's own value or the engine's default make no second load. A default is the one read in the source, so a wrong one there lets two names share a load.
- **Every whole number has a maximum**, 2147483647 unless a lower one is known: engines read most into 32 bits.

**Until the support profiles**, what follows was the rule. Decided by the owner on 2026-12-23: a profile may give `llama-server` any of its options, except a blocked list. On the same day the owner asked for the same on the other engines, and `mlx-serve` got it, until its support profile. oMLX has it in another form: "Engine options on oMLX". Before, a profile had only Berth's own settings, and each new one needed a change of Berth. The rules are in [configuration.md](configuration.md), "Engine options".

- **Why a blocked list.** Among the options are some that let a model run commands on the host (`--tools`, `--mcp-servers-json`), open the engine to others (`--host`, `--connect`), or load other files. The admin key would then be enough to run commands on the inference host, and the provisioning repo has decided that operators cannot. Not chosen: **all options**, for that reason, and **only a list of allowed ones**, which would have to grow with every wish.
- **The risk that stays**: an option that a later `llama-server` adds is allowed until someone puts it on the list. The list was made from all options in its source, and has to be looked at again with each version. The lists for `mlx-serve` and oMLX were made in the same way, until their support profiles. From which source each was made, and when, is in the code beside the list, and in the management API as `blocked_options_from`. Beside the support profile of oMLX is a list of the settings oMLX loads with, for the reason of a failed load. It has to be looked at again too: with a name missing there, a new failure is reported as one from before.
- **No value may look like an option.** After an option that takes no value the engine reads the next argument as an option, so `{"mlock": "--tools"}` would get past a check of the names.
- **Only long names**, so that each option has few spellings to check.
- **The host config has the last word**: without `options` in the engine's `settings`, no profile can use them. Existing host configs therefore mean the same.
- **`cache-ram` is counted.** Berth does not know what other options take, such as `ctx-checkpoints`. `prefix-cache-mem` of `mlx-serve` is not counted, because `overhead_gb` covers it there.
- **Prompts on disk** were allowed for `llama-server` until its support profile (`cache-disk`, `log-prompts-dir`).

### Engine options on oMLX

Built on 2026-12-23: `src/berth/omlx_options.py` has the rules, `src/berth/omlx_settings.py` the file, and `src/berth/omlx.py` carries them out. **Read in the source of 0.8.9, and run with a real one of that version** ("What oMLX does"). oMLX takes no options with a load. It has one set of saved settings for each model, which every load uses. **The owner decided on 2026-12-23 that Berth may change them**, for the options of a profile, and told that this replaces what was set by hand and makes workloads take turns. Not chosen: leaving them to oMLX's own page, which gives every workload of a model the same. Since 2026-12-26 this is only for the options that are load settings. The others have a section of their own below.

| Question | Choice | Why |
|---|---|---|
| When are they written? | Just before the load, while the model is not in memory, in one change with the draft | oMLX unloads a loaded model for many of them. In two changes it could refuse the first because of what the second replaces |
| What does a load without the option get? | What was there before Berth changed it, from `omlx-settings.json` in `data_dir` | Otherwise the options of one workload would act on the others |
| A crash | The file is written before oMLX is, with the old value and every value that Berth may have written | Whichever is in oMLX after it, Berth does not take its own value for the operator's |
| A setting changed by hand since | It is the operator's again, and is what later loads get back | Berth must not undo it |
| The file cannot be written | The load fails, and nothing is changed | What was there would be lost |
| The file cannot be read | An error in the log, and Berth goes on without it | Berth has to start |
| A model oMLX has saved nothing for | Berth first sends it an empty change | oMLX lists the settings of a model only once some were saved. With them, Berth knows the defaults to put back and can name an option that oMLX does not have |
| Did oMLX take them? | Its answer to the change, and the list after the load, have to show them. Otherwise the load fails | It answers `200` and leaves out a setting that is not for this kind of model |
| `false` | A value like any other | Several settings are on by default |

**What stays behind**: an option that no profile gives any more stays in oMLX until Berth loads that model again, and for good when Berth is removed before that.

### Request settings on oMLX

Built on 2026-12-26 (issue 133): `src/berth/omlx_profiles.py` makes, compares and removes the profiles in oMLX, `src/berth/omlx.py` says when, and `src/berth/loads.py` decides which names share a load. Run with a real oMLX 0.8.9 on the same day ("What oMLX does").

Two workloads that differ only in an option such as `temperature` need no other load, because oMLX uses it for a request. It answers both from one load, each under the name of a profile that is kept there, `<model>:<profile>`. **The owner decided on 2026-12-26 that Berth may write profiles into oMLX, within these limits:** it creates, changes and deletes only those that have its own beginning in their name, `berth-`, and never one of the operator's. Accepted with that: a client that calls oMLX directly sees them in its model list, and some can stay behind when Berth is removed.

The worst outcome would be an answer with the wrong settings, or a model outside the memory budget, and no error. So wherever something is not certain, names take turns, as they did before.

| Question | Choice | Why |
|---|---|---|
| Which options are request settings? | Those in a fixed list in `src/berth/omlx_options.py`, named in [configuration.md](configuration.md), "Engine options on oMLX". Every other option separates loads | The trial saw that none of them loads the model again. An option that is missing in the list costs a load, and one that is wrongly in it a wrong answer |
| Which of oMLX's own list are left out? | `max-context-window`, for which some types of model are loaded again, and `gpu-power-limit-w`, which by the source acts on the whole engine. Also an empty text, and `0` for `max-tool-result-tokens` and `thinking-budget-tokens` | The last ones take a setting back, and a profile can only add to what is saved for the model |
| And with a draft? | All options are load settings, as before | In the trial a penalty or a guided grammar in a profile loaded the model again without its draft, and nothing said so |
| What is the model loaded with? | Only the load settings. Request settings are not written into the model's saved settings any more, and what an earlier Berth wrote there goes back at the next load | They would act on every name whose profile leaves them out |
| Which settings does a request get? | Those its name had when it came. A name without any uses the model's own name in oMLX | An edit does not change a request that waits or runs |
| What is a profile called? | `berth-` and a hash of its settings | Other settings make another profile, so an edit needs no change of one that is in use. Names with equal settings use the same one |
| When is one made? | With the first request that needs it after the model was loaded. Berth asks oMLX for the model's profiles, makes it when it is missing, and forwards once oMLX has shown it with exactly these settings. Later requests ask nothing. One behind the first passes it only while a place stays free for each earlier one that waits for its profile | Otherwise, with one request at a time, a stream of others could keep the first one waiting until its hold ends. **Not chosen**: all of them with the load, where one that oMLX refuses concerns names that nobody has asked for |
| Whose is it? | Berth's, if it is in `omlx-profiles.json` in `data_dir`, where it is written down before it is made, under oMLX's name for the model. oMLX keeps profiles by that name too, whatever folder it stands for. It stays written down until oMLX surely has no such profile: after an error it can have kept one. **The beginning of the name is not enough**: another one with the name that Berth needs is used while it has exactly the right settings, and is never changed or deleted | After a crash between the two, Berth finds the name on disk and compares or makes it. If the file is lost, profiles of Berth's stay in oMLX, which does no harm |
| When does one go? | At a look, every 2 s, once no name and no request on this engine can use it. A model in memory can be asked for the profiles of its alias until it is unloaded, also when the alias has other files by now. Berth compares what it wrote down with what is needed, not what an edit has changed | So it also goes when Berth or oMLX was not running at the time. **Never under a request**: by its source, oMLX looks for the settings of a chat request again once it has prepared the prompt, and if the profile has gone by then it uses its defaults and says nothing |
| How does Berth know that it is still right? | At each look it compares those that requests use. A wrong or missing one gets no more requests and is a problem in state while the model is loaded. For the next request a missing one is made again, and a wrong one is put right in place, not deleted first, because a request may be using it. When the model leaves the memory or oMLX is away, Berth starts from nothing | **Not chosen**: asking before each request, which costs a round trip each time and still leaves a moment in between |
| oMLX's `model_fallback` | While it is on, or Berth cannot see that it is off, no profiles are used, and a problem says so. Berth looks every 10 s while a name has request settings, and otherwise once a minute. After one answer that it cannot read it asks again at the next look, and only a second one counts. After oMLX was away nothing is assumed: no profiles until a good answer | A name that oMLX does not know is then answered by its default model, and the answer does not show it |
| oMLX cannot have a profile | For a reason that can pass, Berth tries again once a minute. When oMLX refuses the settings themselves, it tries again after a rescan or a restart. Until then the names with these settings take turns with the others, and a problem says why | It costs loads, and every answer has the right settings |
| Somebody applies a profile of Berth's to the model itself in oMLX | Its settings then act on every name, and oMLX clears the other request settings and the context window that were saved for the model. A problem says so until each setting of the profile is set back on the page of the model there. Until then Berth neither changes nor deletes that profile, and a load that would have to change saved settings of the model fails with the reason | By its source, oMLX forgets which profile was applied when that is deleted, or when saved settings no longer agree with it. The problem would go and the settings would stay |

**How names take turns again.** The status that Berth keeps of each oMLX says whether requests can be given settings there at all (`no_profiles`), and for each set of settings the name to use, or that there is none (`profiles`). The scheduler decides by that alone, so it stays pure. When it changes, the scheduler puts the names, and the requests that wait, into other groups: those whose settings cannot be given with a request need a load of their own, which has them as load settings. Requests that run go on, and those that wait keep their place in time and their hold. Loads that were one count as much memory each as the one, so what fitted together still does.

- **Such a change alone loads, reloads and evicts nothing**, and no idle model is unloaded sooner for it. What is in memory stays until a request needs other settings, a model that was unloaded by hand stays unloaded, and a resident load that failed is not tried again. What was wanted before, such as a reload by hand, still is. A resident model that has the settings of none of its names now stays resident until a load with those is needed.
- **One part of a resident load is resident.** The names of the other parts cannot be served for as long as that lasts, and `rejected` in state says why. It is the part of the first name with the mark. A name whose own settings oMLX refuses comes last: the others keep the load and its mark, and that name is refused. With two resident names the first one in order wins.
- **A request goes by what it was given**, not by what its name stands for now. When its load can never be had beside a resident one, it is refused at once.
- **When profiles come back**, a model that was loaded with one name's own settings is loaded again for the next request: they are saved for the model there, and would act on the other names.

**Not chosen**: one group with several variants in it, where every rule about loads would have to know variants; and turning profiles off for the whole engine when one is refused.

**What is left**, all of it from changes by hand in oMLX:

- A profile of Berth's that is changed there acts on requests until Berth's next look, up to 2 s. After one is deleted, new requests for it get oMLX's `404` until then. **One whose prompt is still being prepared gets oMLX's defaults, and no error** (read in the source of 0.8.9, not seen). If `model_fallback` was turned on in the same seconds, they get an answer from the default model instead.
- A profile of Berth's that is applied to the model on oMLX's page acts on every name until the operator has undone it, as above. Berth does not set the model's settings back, because they are the operator's.
- A profile of Berth's that is renamed there keeps its name for requests, so Berth cannot make another. The names take turns until it is deleted or has its name again, and a problem says so.
- An oMLX that restarts between two looks loads the model by itself for a request that comes in that moment. That is so under the model's own name too.
- A profile of a model that oMLX does not list any more stays in its file, because oMLX deletes none for a model it does not know.
- When a profile of the operator is applied to a model, oMLX itself adds to it what Berth writes for a load ("An applied oMLX profile" below). That was so before.

### The versions of Berth and its engines

The State page shows Berth's own version and that of each engine, for the operator. Nothing in Berth goes by one. Built on 2026-12-25 (issue 130), and changed on 2027-01-01 (issue 222): until then a one-model engine said its version only once it had loaded a model, so after each restart of Berth most said "Not known", and Splash and CrispASR always did. What the values are is in [http-api.md](http-api.md), `engine_versions`.

| Question | Choice | Why |
|---|---|---|
| Where the version of a one-model engine comes from | Berth runs its program with `--version` (owner, 2027-01-01, in `src/berth/program_versions.py`). **This replaces the choice of issue 130**, that Berth runs no engine's command a second time and asks only the running engine | The version is there without a load. The reason against it, that a wrapper could give another version, is met by the next line |
| And when a model is loaded | What the running engine says counts for its engine as long as the model is loaded: `build_info` in `GET /props` of `llama-server`, `server_version` in `GET /props` of `mlx-serve`, `version` in `GET /api/v1/health` of Basalt. It is asked once for each start, in a task of its own | The model may run an older program than the one that is on disk now |
| A program that gives no usable answer | Its running engine is asked, as before, and what it said last stays until the program file changes. Splash and CrispASR say it in no answer of their server, so there the program is the only source | A program may be a wrapper, or not know `--version` |
| When a program is asked | When Berth starts, when an engine or its program is changed, and when the program file has changed, which Berth looks at every 30 s. Once for all engines with the same program. One that was too slow is not asked again before that | An update is seen without a restart or a load |
| What counts as changed | The file that links lead to, by its path, size, time and number. Also each file among the words of the program, for one that runs another | Package managers replace the link's target. What a wrapper script starts in turn is not looked at |
| What a question may do | 5 s at most, then it is killed with all it started. A process group of its own, no input, the empty folder `version-questions` in `data_dir` as working directory, and the environment of an engine without its key. All variables whose names look like a key, or that the host config names for one, are left out too | Nothing waits for it: no start, load or request. It ends at once when Berth is asked to stop, so it adds nothing to that time ("Engine instances") |
| No engine instance | A question is not in `instances.json`, and its memory is not counted | It loads nothing and is over in a moment. If Berth is killed in just these seconds, a program that hangs stays. Windows cannot find what a program left running when it ended by itself, as with an engine |
| The form | That of the running engine: Berth makes `b13368-7b923e60a` of what `llama-server` prints, and leaves out `(fast)` of `mlx-serve` | It does not change with a load |
| When oMLX is asked | `version` in `GET /api/status`, once a minute, and when it answers again after it was away, apart from the looks | It is no program of Berth's. An update restarts it, and a restart that Berth does not notice is seen within the minute |
| What is kept | A text of up to 64 characters that can be printed. Nothing else of the output or answer, and none of it is logged | Neither is to be trusted, and a `/props` also has paths |
| How long | In memory only. Not chosen: a file in the data folder | After a restart of Berth the engine may be another one, and it is asked at once |
| Where it is | Beside the measured memory of the engines, not in `EngineStatus` | Each change of that has the loads decided anew |
| In the management API | In state, for every engine, and why a version is missing. Not chosen: `GET host`, which the UI asks for only when it opens | A version that is learnt later has to reach the page |
| The source of Berth's option lists | Only in the management API, and in the code beside each list. Until issue 222 the State page had it in a column, "Blocked options read from" | It helps whoever maintains the lists, and operators took it for the installed version |

**What the programs print**, seen on macOS with the installed ones on 2027-01-01. Each was run twice as the admin account, with no input, ended by itself in 0.1 s or less with exit code 0, and left no process and no file:

| Program | Prints | Where |
|---|---|---|
| `llama-server` 1.2.0 | `version: 1.2.0 (build 13368, commit 7b923e60a)`, then a line about the compiler | Error output |
| `mlx-serve` 26.12.6 | `mlx-serve 26.12.6 (fast)`, then its libraries, a line each, `llama.cpp b13435` among them | Output. A line `[mem] ...` goes to the error output |
| Basalt 0.24.0 | `0.24.0` | Output |
| Splash 1.9.2 | `Splash 1.9.2` | Output |
| CrispASR 0.8.61 | `=== build info ===`, then lines such as `version       : 0.8.61` and `git sha       : 1c8cfaab` | Output |

**Berth asked the same five there** on the same day: a test Berth of this code, started by hand beside the installed one, with no model loaded. All five versions were in state within 0.7 s of its start. A script that hung with a child was ended after 5 s, and both were gone. An update by a link that was replaced showed after 30 s. Asked to stop during a question, Berth ended in 0.1 s and left no process, three times out of three. Not checked there: Berth as a service of launchd, and a loaded model that runs an older program than the one on disk, which is tested with a fake engine.

The UI asks for `GET host` again after signing in. Berth ends every session when it restarts, so a page that stays open over an update shows the new version of Berth too.

### Measured memory

Built on 2026-12-23 (issue 77): state and the State page show what the models take beside what Berth reserves for them. **Until 2027-01-01 it never counted**, because it moves with every request, and a short peak could evict a model that is needed again a second later. Now what is measured beyond the least is reserved as well: "Counting what a load uses" below has why. **The owner decided on 2026-12-25 what comes after the first release** (issue 112, not built): Berth remembers the highest memory it measured for a load with the same settings, and reserves that or the estimate, whichever is larger.

| Question | Choice | Why |
|---|---|---|
| A one-model engine | Berth reads the memory of the engine instance's process, and of those it started, each time state is asked for, and for the two rules below | It is Berth's child, so nothing has to be asked of the engine. Nobody needs it, nothing is measured |
| On macOS | The larger of the resident size and the physical footprint | The footprint has GPU buffers but not the pages of a mapped model file, and `llama-server` maps its files unless told otherwise. The resident size has those pages, but not all GPU buffers. The sum would count much twice. With a mapped file and a large context the number could be too low, but was not with any of the three engines, below |
| Elsewhere | The resident size | Memory on a separate graphics card is not in it |
| A model in oMLX | `actual_size` of `/admin/api/activity`, which Berth asks for every 2 s anyway | There is no other number for one model. By its source (0.8.8) it is how much the process grew **during the load**, or an estimate of oMLX's when it did not grow. It stays as it is while the context grows, so state says that it is from then |
| The oMLX pool or maximum | `memory_pressure.current_bytes` of the same answer: the whole process now | It has what `actual_size` leaves out: context, caches, and what oMLX takes without a model. It can be above the pool or maximum, which limits what Berth loads, not what oMLX takes. For a shared budget it goes into the budget's number in place of the loads |
| A model Berth did not load | Named in state, with its size | It keeps new loads out, and state only said that there was one |
| A number that is missing or makes no sense | `null` | It is only shown, so it is no reason to stop using an engine |
| What the catalog is told | Unchanged: `used_bytes` is the reserved memory | It needs nothing else |

Not in `EngineStatus`: a change of that has the loads decided anew, and these numbers always move.

**Seen on Windows on 2026-12-24**, with a real `llama-server` of LM Studio on the CPU, a chat model of 1.95 GB and `--cache-ram 0`. Sizes in GB. The reserved size was 2.34 each time, as the files and the factor give it:

| Requests × context | Model file | After a short prompt | After a prompt of 4898 tokens |
|---|---|---|---|
| 1 × 512 | Mapped | 2.49 | |
| 1 × 512 | Not mapped (`--no-mmap`) | 2.05 | |
| 2 × 8192 | Mapped | 3.47 | 3.89 |
| 2 × 8192 | Not mapped | 3.02 | 3.08 |

- The number is what Windows gives as the working set of the engine's process, plus the 8 MB of the console host that Windows starts beside it. In the one case where both were read at once, the sum was exact.
- With a mapped file it is higher by up to 0.8 GB. Windows can take the pages of the file back, so not all of it is needed.
- **The estimate was too low for the long context**, by up to two thirds, because it does not depend on the context. Issue 112 is meant to correct that.
- On 2026-12-25 a 9B chat model of 5.48 GB, 1 × 4096, with `--cache-ram 1024` and a mapped file took 11.5 GB on the CPU build and 5.8 GB on the ROCm build. The reserved size was 7.65 GB. The CPU build keeps most weights twice: 5219 MiB mapped, and 4312 MiB that it repacks for the processor. So the estimate was too low by half there (issue 112).
- **Embeddings and rerank with a long context take many times the files**, on the same day, because Berth raises the batch to the context length. Sizes in GB, after inputs of up to 5138 tokens for embeddings and 6102 for rerank:

  | Model | Context | Reserved | CPU build | ROCm build |
  |---|---|---|---|---|
  | Embeddings, 0.44 | 8192 | 0.53 | 5.94 | 0.91 |
  | Rerank, 0.037 | 8192 | 0.04 | 1.81 | 0.61 |
  | The same rerank model | 512 | 0.04 | 0.06 | 0.26 |

  What is on the graphics card is not in the numbers of the ROCm build. State `memory_gb` for such a model, until issue 112 is built.

**Seen on Linux on the same day**, with a real `llama-server` b13683 on the CPU, a chat model of 0.145 GB and `--cache-ram 0`. Sizes in GB. The reserved size was 0.174 each time:

| Requests × context | After a short prompt | After a prompt of about 2900 tokens |
|---|---|---|
| 1 × 512 | 0.203 | |
| 2 × 8192 | 0.570 | 0.586 |

- The number is the resident size that `/proc` gives for the engine's process, the same to three decimals each time.
- It was the same with and without a mapped model file (`--load-mode none`): the pages of a mapped file count here too.
- For so small a model the estimate was too low even with a short context, and for the long one the engine took more than three times as much.

**Seen on macOS 27.2.1 on Apple silicon on the same day**, with a small chat model as a GGUF file of 0.81 GB and as MLX files of 1.00 GB. Each engine ran alone behind a Berth of its own, beside the models the host serves. Homebrew's `llama-server` (b13368) had all layers on the GPU and `--cache-ram 0`, `mlx-serve` was 26.12.6 with a prefix cache of 2 GB, and oMLX 0.8.8. Sizes in GB:

| Engine | Requests × context | Reserved | After a short prompt | After a prompt of about 4800 tokens | Resident size and footprint, at the end |
|---|---|---|---|---|---|
| `llama-server`, mapped file | 1 × 512 | 0.97 | 1.06 | | 1.06 and 0.20 |
| | 2 × 8192 | 0.97 | 1.29 | 1.35 | 1.35 and 0.48 |
| | 2 × 65536 | 0.97 | 2.70 | 2.76 | 2.76 and 1.90 |
| `llama-server`, not mapped | 1 × 512 | 0.97 | 1.34 | | 1.34 and 1.27 |
| | 2 × 8192 | 0.97 | 1.56 | 1.62 | 1.62 and 1.55 |
| `mlx-serve` | 2 × 8192 | 5.23 | 0.93 | 1.01 | 0.55 and 1.01 |
| oMLX, the model | 2 requests | 2.37 | 1.51 | 1.51 | |
| oMLX, its whole process | | | 1.81 | 1.86 | 2.02 and 1.99 |

- For the two one-model engines the number is the larger of what `ps` and `footprint` say, the same to three decimals each time. Activity Monitor's "Memory" is the footprint, so **it shows far less than Berth for a `llama-server` with a mapped file**. Berth's number is the right one there: the file is in memory too.
- **It was not too low with a mapped file and a long context.** The resident size of `llama-server` had the file and its GPU buffers: a little more than the footprint and the mapped pages together. That of `mlx-serve` has only a part of its GPU buffers, so both numbers are needed. An engine that maps its file and whose GPU buffers are not in the resident size would still be shown too low. None of these does.
- What oMLX says of its process was 0.14 GB below the footprint. By its source it leaves out graphics memory that it has let go of and the system has not taken back, which was 128 MB. Without a model in memory the two were nearly the same.
- oMLX's number for the model was 1.51 while its process had grown by 1.73 after the first answer. It stayed the same after the long prompt, as expected.
- The estimate for `llama-server` was too low every time, and by almost two thirds with the longest context (issue 112). For `mlx-serve` its fixed part was far more than this model had after its answers. While it worked it took more: up to about 2.4 GB.

**Seen on macOS 27.2.1 on 2026-12-25**, with [mlx-serve-check.md](mlx-serve-check.md), section 6: the most that Berth measured in each phase, five times a second. The long prompt had about 27,000 tokens, each load had 2 requests at once and a context of 32768. `mlx-serve` had a prefix cache of 2 GB, a factor of 1.2 and 4 GB more. Sizes in GB:

| Load | Files | Reserved | Loading | Short answer | Long prompt | Two at once |
|---|---|---|---|---|---|---|
| Chat, `mlx-serve` | 1.02 | 5.23 | 1.07 | 1.21 | 3.35 | 3.82 |
| Chat, `mlx-serve` | 3.58 | 8.30 | 1.66 | 3.26 | 8.33 | **8.67** |
| Chat, mixture of experts, `mlx-serve` | 15.64 | 22.77 | 16.30 | 16.01 | 20.60 | 21.37 |
| Embeddings, `mlx-serve`, 200 inputs of 300 words | 1.21 | 5.45 | 1.43 | 2.71 | | |
| Chat, `llama-server` | 0.81 | 2.05 | 1.87 | 1.90 | 2.03 | **2.49** |
| Chat, oMLX, its whole process | 1.02 | 2.37 | | 1.97 | 1.97 | **5.23** |

- Bold is above what was reserved. Long prompts in parallel do that on every engine, because no estimate knows them (issue 112).
- The system's own peak of the footprint was 3.64 for the first row, so the measurement missed nothing.
- The draft of the second model added nothing to be seen in answers of 4000 tokens: 3.43 and 3.57 GB.
- Free memory was back after the unload.

### The supported context length

Built on 2027-01-01 (issue 231, rule 1 of issue 206), in `src/berth/resolve.py`. What it does is in [configuration.md](configuration.md), "The context length". Tested with a fake catalog, and with a real Splash and `mlx-serve` on macOS.

| Topic | Decision | Reason |
|---|---|---|
| No length is set | The shortest of the model's own, what fits in the budget alone with its requests in parallel, and the engine's maximum | One default for every model is too short for most and too long for some. On these engines the context only takes memory as it grows, and Berth counts that ("Counting what a load uses") |
| What else is loaded | Does not count, and neither do resident models | The length is a load setting. If it went by free memory, a model would be loaded again with every change, and clients could not rely on it |
| A length that somebody set | Used as it is, with a warning when it is above the model's own or seems not to fit | The memory per token is an estimate, and for a model with a sliding window far too high. A refusal would forbid what works |
| The engine's maximum | Optional, and only for what Berth chooses. Not chosen: leaving it a limit for everybody | It was a guess that the operator had to make for all models at once. Saved ones are kept |
| `llama-server` | For chat the length is the most, and each load gets what fits ("The context of `llama-server`", below). Embeddings and rerank keep the engine's default | It takes the memory for all of the context at the load. For the other tasks the batch grows with it, which the catalog's number does not have |
| Splash | Gets no length when nobody has set one, and picks it at the load. State then says which. Not chosen: working it out from the memory that the load reserves, as built first | Splash is started with that memory as its limit, and knows what it can leave on the SSD. The worked-out length was far too short ("With a real Splash", below). Always asking for the model's own length was not chosen either: where it does not fit, Splash does not start |
| Splash with a maximum below the model's own length | The worked-out length, and never below the engine's default because of the memory | Splash takes only an exact length, so a maximum cannot be given to it as one. An exact length that is above its memory stops the start |
| Steps of 1,024 tokens, and less than 2,048 counts as not known | For what the memory bounds | The model is not loaded again for each small change of the budget. A number that leaves room for less is wrong or the model hardly fits, and the speed could not be measured with it |
| The form asks Berth | `POST context-length` with what is not saved yet | The requests in parallel, the draft, the engine and `memory_gb` all change the answer, and the rules stay in one place |

Changing the catalog's numbers, the budget or the engine is the same as an edit of the length: the load with the old one finishes its requests.

**With a real Splash** (1.9.2, 2027-01-01): Qwen4-35B-A3B as a GGUF of 35.2 GB with its draft, made for 1,048,576 tokens, behind a test Berth on the inference host. The fake catalog said 23,040 bytes for a token, worked out from the model's layers. Splash's own plan had about 11,000.

| Reserved | Worked out, as built first | The model's own, set by hand | Picked by Splash, as it is now |
|---|---|---|---|
| 45.2 GB, from the files | 311,296, and 77,824 with 4 requests in parallel | Starts, as fast | 1,048,576, also with 4 in parallel |
| 14 GB | Not known, so the default of 16,384 | Does not start: at most 434,161 fit | 65,521 |

Two prompts of 136,058 tokens at once were both answered in the load for 4 requests, the second after the first. A prompt near the full length was answered later that day: 998,290 tokens in 128 s, with the process at 36.3 GB at the most, where 45.2 were reserved. Muse-Glimmer 1.5 30B, which is no mixture of experts, as MLX with the draft of its family, got 921,489 of its 1,048,576 tokens from Splash and answered a prompt of 47,905. Its process took 24.0 GB at the most of 32.1 reserved. Not run: another family, and two Splash processes at once.

**With a real `mlx-serve`** (26.12.6, 2027-01-01), a fake catalog and no length set, the models started with their own 262,144 tokens:

| Model | Files | Prompt | Time | Most of the process | Most reserved |
|---|---|---|---|---|---|
| Gemma 4 26B-A4B, 4 bits | 15.6 GB | 233,281 tokens | 207 s | 30.7 GB | 30.6 GB |
| Gemma 4 31B, 4 bits, dense | 20.5 GB | 38,906 tokens | 59 s | 37.8 GB | 33.0 GB |

The dense one was up to 8.5 GB above what was reserved, for about 2 s at the end of reading the prompt ("Counting what a load uses"). The Muse-Glimmer build above does not load on `mlx-serve` (`MissingWeight`).

### The context of `llama-server`

Built on 2027-01-01 (issue 232, from the table of issue 206). `ContextSizing` in `src/berth/memory.py` has the numbers, and `src/berth/loads.py` decides ("The context of a load that has the memory for all of it from the start"). Run on macOS on 2027-01-01 with `llama-server` 1.2.0 (build 13368) and an 0.8B model, with a fake catalog and a budget of 4.6 GB. Beside another model it got 58,368 of its 262,144 tokens, and a second name shared the load. A conversation of 79,000 tokens waited for a running answer, had the model loaded again with all 262,144, and was answered. The process then took 4.50 GB, and 4.46 GB was reserved. A prompt of 60,010 tokens that was estimated at far fewer was refused, and answered when it was sent again.

| Topic | Decision | Reason |
|---|---|---|
| How long | All that fits in the memory free at the start, up to the length of the name. Nothing is evicted for the extra | The owner's decision in issue 206. A model alone on the host can use all of it, as on the engines that grow |
| What is not free | The sizes of the models that were asked for and are not loaded yet, and of those to be kept loaded when possible, as far as they fit beside it | Otherwise the first of several to be loaded would take the room of the others, and have to go at once |
| What is left over | The part of `overhead_factor`, which counts as room for the context everywhere else | What the engine takes beside the files and the context has to fit too. Without it the budget is used up to the last byte, and requests would wait for each other |
| What stays free on the host | `keep_free_gb`, and 2 GB more | The host loses more than the process shows: 1.2 to 2.3 GB with `llama-server` on macOS on 2027-01-01, for processes of 7 to 34 GB. Without this a small model had the host 0.5 GB below `keep_free_gb`, and was unloaded after 30 s without a request |
| At the least | The estimated prompt and 8,192 tokens, and no more than there can be. Without a request the engine's default | Berth reads no field but `model`, so it does not know how long an answer may get, and the engine ends one at the end of the context |
| Loaded again | When a request needs more than the load has, and enough can be had once what may be unloaded is gone, or at least half as much again | The estimate can be too high, as with an image. A context that gets longer each time, by so much, cannot go on for ever |
| Memory for a longer context, while requests still run | Later loads leave it, as for a context that grows | Otherwise one of them could take it, and the request that came first would wait until that one is done |
| The request that it is loaded for | Goes to the engine whatever is estimated by then | No model is loaded for nothing, and it does not start over |
| A prompt that the engine refuses as too long | Berth reads the number of its tokens in the error, and estimates by that from then on. Not chosen: sending it again by itself | Otherwise the same request would fail each time. To send it again Berth would have to keep requests after they were passed on |
| The load settings | Have the length of the name. What the load has is no part of them | Names that share a load go on sharing it, whatever it has now |
| Resident models | Leave room for the other resident ones and the largest of the rest, and are loaded again shorter when another model waits that could then be started. New requests wait meanwhile, as in a drain. Both the budget and the free memory of the host count | They make way for nobody, so a resident model with all the memory would keep every other one out |
| Just after a model is gone | The context is chosen only after the next look at the free memory of the host | For about 2 s the system may count too little as free, and the context would be too short until the next start |
| Free memory of the host, short for another model | An idle load that has more context than it needed goes at once, without the wait that holds for other idle loads | Berth gave it the memory only because nobody else wanted it |
| With `memory_gb` | The context that fits in it, fixed, and never below the engine's default. A load that was there before with less is loaded again for the first request that needs more | Somebody has said what the load takes |

Two such models that are used in turns each take all the memory and so unload each other, also when both would fit with shorter contexts. That follows from the first row. A shorter length for both, or a `memory_gb`, avoids it. Seen on 2027-01-01: with a budget of 88 GB, a model of 35 GB for 2 requests at once took 970,752 tokens and 81 GB. To load a model again Berth has to unload it first. When the catalog will not give its files again, it is gone, as after any eviction.

**With large models** (2027-01-01, the same `llama-server`, a fake catalog, a budget of 90 GB and `keep_free_gb: 12`):

- Qwen4-35B-A3B with 35 GB of files, for 4 requests in parallel and beside a model that counted as 42 GB, got 51,200 tokens per request. Four prompts of 14,917 tokens at once were all answered after 34 s. A prompt of 62,915 tokens that came while an answer of 1,500 tokens ran waited for its end, had the model loaded again with 68,956 tokens in 2 s, and was answered. The process had 31.8 GB, and 43.2 were reserved.
- A model with 64 GB of files got 519,168 of its 1,048,576 tokens alone. Its process had 55.6 GB, and 78.0 were reserved.
- With `keep_free_gb` as what bounds the context, a small model for 4 requests got 109,568 of 262,144 tokens and stayed loaded, with 1.6 GB more free than `keep_free_gb`. Before the 2 GB in the table it was unloaded after 30 s, and would have been each time. When another model was asked for, it made way at once.

### Counting what a load uses

Built on 2027-01-01 (issue 229, from the design of issue 206). Until then a load reserved one size for its whole life, and the context was not in it. On Basalt a prompt of 504,516 tokens took 18.3 GB where 10.4 were reserved, and a model alone on a large host could not be given the memory that nobody else used. The rules for the operator are in [configuration.md](configuration.md), "Memory". `src/berth/use.py` counts one process, and `loads.py` decides.

| Question | Choice | Why |
|---|---|---|
| What is reserved | The least of the load, or what its process was last measured at, or what it had before the requests whose prompts are still being read, plus what those are expected to take. The largest of the three | The fixed part has room for some context already, so adding the two would count that twice |
| The least | The estimate or the stated `memory_gb`, as before | It covers the working memory of a request, which no number per token does, and it stays when nothing can be measured |
| The estimate of a request | The bytes of its body, times the most tokens a byte had in the last ten requests to that model, at first 0.25, times the memory per token from the catalog. At most the context length | Nothing more of a request is read than before. The engine says how many tokens the prompt had. One with a picture has many bytes for few tokens, so the highest counts |
| How long an estimate holds | Until the first measurement after the request's first output, on oMLX one that was asked for 2 s after it, else until the request is over | The prompt has been read by then, so the process has what it takes |
| A memory per token that is missing or makes no sense | Nothing is estimated | Growth is still measured |
| Where a request is estimated | On `mlx-serve`, Basalt and oMLX, for chat | `llama-server` takes the context of all its slots when it loads the model, so it counts from then, a cache type of 32 bits with its double and a smaller one as 16 bits. Splash stays below the limit it is given |
| When it is measured | Once a second while a load has a request, 1 s after a load was last used, and every 10 s while an idle one counts as more than its least or is for sound | Seen on macOS: one look at a process takes 1.6 ms |
| A request that needs more than is free | It waits at the head of its queue, and idle models go for it at once, as few as are enough. When they are not, busy ones are drained at once. The request that came first is served first, also across models ("One order for memory") | Free memory waits `drain_after_s` before it evicts, but this is no guess about other programs: it is what the request is about to take |
| An estimate above all there can be | What can be had is reserved and the request goes to the engine, once nothing else runs in that process. On oMLX later requests for its other models wait behind it until then | Otherwise a model that is never without a request would keep it out for good. The number can be far too high, for a model with a sliding window many times. The owner decided that Berth warns and never refuses for it. For the same reason neither "never fits" nor the check of the resident models counts the context of a `llama-server` |
| A process that has grown beyond the budget | Idle models go at once, but the one that was used last stays. When none is left, no new request starts in that part of the budget while one runs | Without that exception a model whose estimate is too low would be unloaded after each request, and loaded again for the next. A running answer is not cut off: the engine's own guard decides |
| Growth and `keep_free_gb` | The same rules with what the host has free. What running requests have taken is the most that is evicted for it | When other programs take the memory, that may pass |
| oMLX | One process for all its loads, so what is beyond the sum of its loads counts for the one used last, up to the pool or maximum. Beyond that, its own idle models go | It says nothing of the context of one model, and it keeps to a limit by itself. After an unload a number from before counts for nothing, because oMLX says what it had up to 2 s ago. A model that starts there is added to the last number until it is loaded, or the two would hide each other |
| Speech and transcription | The whole size while there is a request or nothing was measured yet, else what the process has. On oMLX, the files | Kokoro takes 12.3 GB for a moment and 0.6 between requests |
| Images and video | As before: the size never moves | Settled in triage |
| A load that starts | Needs its least, as before, and is not held back by what its first request will take | The request is looked at once the model is loaded, when it may need others to go |

**Seen on macOS 27.2.1 on 2027-01-01**, with Gemma 4 E2B (3.5 GB of files), a test catalog that said 18,432 bytes for a token, and a conversation whose three prompts had 12,765, 57,401 and 120,325 tokens, most of the earlier ones from the engine's cache. Sizes in GB, the process measured ten times a second:

| Engine | Least | Loaded | Most of the process, for each prompt | Most reserved | Reserved after it |
|---|---|---|---|---|---|
| `mlx-serve` 26.12.6, prefix cache of 2 GB | 4.94 | 3.09 | 7.74, 9.49, 11.92 | 5.52, 8.58, 11.89 | 4.94 |
| Basalt 0.24.0, prompt cache of 2 GiB | 6.09 | 3.43 | 4.50, 5.20, 7.08 | 6.09, 6.09, 6.77 | 6.09 |
| oMLX 0.8.9, its whole process | 4.44 | 5.33 | 5.83, 6.94, 8.61 | 5.14, 6.15, 7.72 | 4.57 to 5.52 |

- **Once a second costs next to nothing**: 1.4 to 1.8 ms for each process, and less than 2 % of one processor for Berth, with the questions of the test.
- **It does not see all in time.** `mlx-serve` took up to 5.3 GB more within one second when it began to read a prompt, so it was up to 3.5 GB above what was reserved for up to a second, Basalt up to 0.6 and oMLX up to 1.4. A dense model of 20.5 GB on `mlx-serve` was up to 8.5 GB above it, for about 2 s. With large models keep that in mind for `keep_free_gb`. A shorter interval would not change that much: the memory is taken before anything can be unloaded for it. `overhead_gb` is what covers it, and in the example it is 5 GB for `mlx-serve`, where this test had 1.
- **What the context takes is the smaller part** for so small a model. Most of the peak is working memory for reading the prompt, which the memory per token does not have.
- The first estimate was too low by a third: the prompts had many numbers, at 0.36 tokens a byte.
- oMLX's own number, by which Berth goes, was up to 0.4 GB below what the system shows for its process, as on 2026-12-24, and it is up to 2 s old.
- With a budget of 11 GB, an idle model on `mlx-serve` was unloaded for a prompt of 136,037 tokens on Basalt before that was forwarded, and the event says so. Basalt then counted as 7.62 GB where it had started with 3.94.
- **Not run**: speech and transcription, and a real catalog that sends the number. Larger models and Splash ran later that day: "The supported context length".

Not chosen: **refusing a request that cannot fit by the estimate** (above); **measuring only on events**, which misses a prompt that is read for a minute; and **counting the engine's own numbers for its caches**, which each engine gives in another way or not at all.

### Free memory

Built on 2026-12-24. The owner decided that low free memory holds a load back, and does not only show, and that idle models are unloaded for a load that has waited long enough. The estimates are guesses, and the budget knows nothing of other programs, so several engines side by side could together take more than the host has. How it behaves is in [configuration.md](configuration.md), "Free memory".

| Question | Choice | Why |
|---|---|---|
| Is it on | Only when the host config has `keep_free_gb`. The number is always shown | On a host with a separate graphics card the system's number says nothing about where the models are. And on macOS it can still be too low, below |
| What is free | `available` of psutil. On macOS that is free plus inactive memory, and since issue 189 Berth adds the file pages that the system calls active and that no engine needs: "File pages on macOS" below | Without them the number stayed too low after a `llama-server` with a mapped file had ended |
| What a load may use of it | Free memory, less `keep_free_gb`, less what each load in memory may still take: its reserved size less its measured one, never below 0. For oMLX, the reserved size of all its loads less its whole process | A load that has just started has taken nothing yet, so several could start in the same free memory. One that takes more than its estimate counts as what it takes, because that is no longer free |
| When a measured size is too low | The load is taken to have more to come than it has, so others wait longer than they need to | The safe side |
| When a size is not known | A loaded model is taken to have what is reserved for it, one that is loading to have nothing | The same |
| When it is measured | Before a load starts or anything is unloaded for it, again every 2 s while one waits, and again when a model has come or gone. Every 5 s while nothing waits and an idle model could be unloaded | It moves with everything the host does. That a request to a loaded model measures nothing ended on 2027-01-01: see "Counting what a load uses" |
| Just after a model is gone | For 2 s, a measurement that shows too little unloads nothing more, is no event, and takes nothing from the load that the memory is kept for. A load that fits by it starts at once | By oMLX's source, macOS counts memory that was given back as free up to 0.9 s late. One such number cost a second idle model that did not have to go (issue 186). On 2026-12-31 it was counted within 1 s on macOS, in two or three runs each on `mlx-serve` and oMLX with 16 GB and on `llama-server` without file mapping with 24 GB. The price: when memory really is still short, the next idle model goes up to 2 s later |
| What is unloaded for it | Idle models of any engine, once the load has waited `drain_after_s`, and only when that is enough by what was measured. They are chosen as for the budget, but each counts as what it really gives back | Free memory also falls for moments, and because of other programs. The wait keeps a short peak from costing a model that is needed again a second later. Without any eviction, an idle model could keep a request waiting until it fails |
| What is not | Resident models and those with a request in flight. **Not chosen**: draining a busy model, as is done for the budget | The number is less sure than the budget, and a drain makes the clients of a model that works wait |
| With the budget | An eviction or a drain that the budget asks for is done only if the host then has enough free memory. When both are short, the idle models for free memory go after `drain_after_s`, and after a drain. A request to a loaded model is the exception ("Counting what a load uses"): what it needs is known, so busy models are drained for it also when only free memory is short | Nothing is unloaded in vain |
| Who goes first | The order of "One order for memory", which counts for free memory too. Only a load that the host has too little for, whatever goes for earlier ones, keeps no turn while that is so | When it can start is not up to Berth before that, and it would hold up loads that fit |

**When nothing waits** (issue 192, built on 2027-01-01). Until then low free memory unloaded nothing unless a load waited, so a host whose other programs had grown stayed short of memory beside idle models. The owner decided: measure every 5 s, and unload one at a time.

| Question | Choice | Why |
|---|---|---|
| When a model goes | When every measurement of the last `drain_after_s` was below `keep_free_gb` | A short peak passes, such as that of speech. A time without measurements counts for nothing |
| With `drain_after_s` at `hold_s` or above | It still holds here | The reason for never doing it is that no request waits that long, and here none waits |
| Which | One idle model, in the order of every eviction | Never a resident one or one with a request in flight, and nothing is drained |
| The next one | After a whole `drain_after_s` again, counted from when the first is gone and its memory can be seen | The first may have been enough |
| When it does not help | If free memory has not risen by half of what the model had, nothing more goes until there has been enough once. An event says so | Another program is taking the memory as fast as Berth gives it back, or the number is wrong. All models would go for nothing. It is judged within about 10 s after the model is gone, and not at all when another model was loading meanwhile, because the measurement then shows nothing. Of a model on oMLX, whose own memory nobody knows, its files count |
| An unload that hangs, as while oMLX does not answer | After 120 s the next model can go | One engine must not keep the memory of all others |
| An edit, or a new inventory | Changes nothing of this, unless it changes `keep_free_gb` or `drain_after_s` | Edits and inventories come often |
| While a load or a request waits for memory | Its own rules count, and the time starts again | They unload only what is enough for it |

Not chosen: **a setting of its own**, because `keep_free_gb` already says what has to stay free; and **unloading as many as are needed at once**, because the cause is not known.

**Seen on macOS on 2027-01-01**, with three idle models and a program that took 11 GB. `keep_free_gb` was set high, at 89, so the host itself was never short. The model used longest ago, of 15.8 GB, was unloaded 37 s after the program had started, with the right event. The two others stayed for the 70 s that were watched. An unload that does not help, and a host that is really short, were not tried.

#### File pages on macOS

Built and measured on macOS on 2027-01-01 (issue 189). macOS keeps the pages of a file that nobody uses any more, and calls many of them active. It drops them when memory is needed, but `available` does not have them. Seen on 2026-12-24: after a `llama-server` with a mapped file of 0.81 GB had ended, the number stayed 0.75 GB lower for the three minutes it was watched. On 2026-12-31, with a mapped file of 35 GB, it was still 4.4 GB lower 4 minutes after the unload.

The pages of a **loaded** model are file pages too, and a number that is too high lets Berth load into memory that is not there. So wherever the numbers leave a choice, the lower result is taken:

> The lowest of these three, and never below 0:
>
> 1. free + inactive + (active file pages − what engines may have mapped, never below 0)
> 2. free + inactive + active file pages − what engines have mapped and is not wired
> 3. the host's memory − what the engines have
>
> where active file pages = file-backed − inactive − speculative, never below 0

The second is there because of what the measurement showed: **some minutes after the last request, the pages of a loaded model that maps its file become inactive, and `available` then counts a model in memory as free**, 38 GB too much with the file below. So the old number could be too high as well as too low.

| Part | Where from | Why |
|---|---|---|
| File-backed, and the others | `host_statistics64` of macOS, all from one call. `vm_stat` shows the same. Wired pages are not among the file-backed ones | One call, because pages move between the groups |
| Less the inactive ones | All of them are taken to be file pages | They are counted already, and macOS does not say how many of them are file pages |
| Less the speculative ones | Read from a file ahead of need | They are in the free **and** in the file-backed number, by the source of the kernel. oMLX, where the idea comes from, does not take them off |
| What one process of an engine may have mapped | Its resident size less its footprint. All of the resident size when the footprint is larger | The footprint leaves out the pages of a mapped file. When it is larger, it has something that is not resident, such as GPU buffers, and the difference says nothing |
| And what is compressed on the whole host | Added to that, up to the resident sizes of all engines | A footprint also has what was compressed, which is not resident, and so hides as many mapped pages. macOS does not say whose it is |
| What is mapped and not wired | What the engines have mapped, this time at the least: resident size less footprint, and 0 when that is below 0. Without the files of the processes that explain the wired memory of the host: those that together come closest to it without being above it. When others come as close but for 1/32 of the host's memory, those with the fewest mapped pages | While the GPU works with a model, and for about 3 to 5 minutes after, all of it is wired, and its pages are in none of the other numbers. Taken off all the same, they would count twice. Later none of it is wired. macOS does not say whose wired memory is: for an engine instance it gave 0 |
| Less what the engines have | The larger of resident size and footprint, for each process | Inactive pages can be a loaded model's. A file that two engine instances map counts twice here, so the number is too low then |
| Which processes | Those of Berth's own engine instances, also while they start or stop, and of each oMLX: what listens on its port. With the processes they started | An oMLX at whose address nothing listens has none |
| When something is not known | `available`, as before. That is so when a call fails, when the numbers contradict each other, and when a process of an engine cannot be seen, as that of an oMLX under another account | |
| After a kill | `available`, without file pages | The pages of the killed engine's file would hide that its own memory did not come back |

The engines are read after the pages: what an engine maps in between is then taken off, and not missed.

**How wrong it can be.** Too low: by the inactive pages that are not file pages, by what is compressed while an engine is loaded, and by all that an engine has resident while its footprint is larger. Once a loaded model is idle, also by the inactive pages that are another program's own. **Too high: by the file pages that other programs have mapped and use, as far as macOS calls them active.** That is at most what was added, so it is never more than file-backed less inactive less speculative. The system can drop these pages and read them again, so nothing is lost, but that program gets slower. It can be as much as a whole model file when an engine that Berth does not know, such as a `llama-server` started by hand, has one mapped. While a loaded model is idle, also by its mapped file, if other programs have as much wired as that model has in all: then it looks as if it were in use. That is the mistake `available` makes every time.

**Seen on macOS 27.2.1 on Apple silicon with 137 GB on 2027-01-01**, with a `llama-server` 1.2.0 behind a test Berth and the largest GGUF file there, 64.19 GB. It had 42 GB of it in memory, mapped or not. A program beside it, an oMLX that Berth did not know, had about 8 GB wired all the time. Sizes in GB:

| When | Resident size and footprint | `available` | Berth | The beginning, less what the engines have |
|---|---|---|---|---|
| Nothing loaded | | 116.6 | 120.0 | |
| Mapped, after an answer | 42.15 and 0.78 | 76.1 | 76.1 | 77.9 |
| Mapped, idle for 200 s | 42.15 and 0.63 | 76.4 | 76.4 | 77.9 |
| **Mapped, idle for 320 s** | 42.15 and 0.63 | **116.0** | **77.9** | 77.9 |
| Gone for 1 s, and for 60 s | | 116.5 | 120.0 | 120.0 |
| The same file mapped again | 42.15 and 0.77 | 76.2 | 76.2 | 77.9 |
| A second one beside it, 0.81 GB, mapped | 1.16 and 0.30 | 76.2 | 76.2 | 76.7 |
| Both idle, then the second one used | 1.16 and 0.43 | 115.4 | 75.9 | 76.7 |
| The large one gone, the second one there | 1.16 and 0.30 | 116.7 | 118.1 | 118.9 |
| Not mapped (`load-mode` `none`), after an answer | 42.15 and 42.23 | 75.8 | 75.8 | 77.8 |
| Not mapped, idle for 200 s | 42.15 and 42.09 | 75.9 | 77.8 | 77.9 |
| Gone for 1 s | | 118.2 | 120.2 | 120.0 |
| `mlx-serve`, files of 1.02 GB, after an answer | 0.54 and 1.11 | 116.8 | 118.7 | 118.9 |
| Gone for 1 s | | 118.0 | 120.4 | 120.0 |

- Resident size less footprint was within 0.2 GB of what `vmmap` gives as the resident part of mapped files, for each `llama-server`. `mlx-serve` has none mapped, and its footprint is the larger one.
- After an unload most pages of the file were inactive at once, so `available` was only 2 to 4 GB below Berth's number, as it was before the load.
- Before the oMLX had a model, an earlier formula with only the first and the third number gave 96 GB for the idle model, where 87 was right. With the oMLX's memory beside it, one that took all wired memory above 1/32 of the host's for the model's gave 84 where 78 was right. Hence the second number, and that a model is wired as a whole or not.
- Nothing was short of memory, and hardly anything was compressed (0.15 GB). **Not measured**: a host that is short, two large models, and an oMLX that Berth attaches to.

**Not chosen**: taking off the whole resident size of every engine. That needs no assumption about the footprint, but it takes off a model that is not mapped too, and then hardly anything is left to add while one is loaded. It is the way out if the difference turns out not to be good enough on some engine.

The scheduler stays pure: it asks for a measurement (`Measure`) and is told the answer, as with `Look`. The time between the measurement and the moment a model has taken its memory cannot be closed: another program may grow in it. What oMLX has is also from Berth's last look, up to 2 s before. `keep_free_gb` is for both.

### The GPU limit of macOS

Built on 2026-12-25 (issue 123). Since 2026-12-31 (issue 190) the advice has a highest value, and the limit is read again. `berth check` and the State page warn also about a limit above 95 % of the memory. macOS limits the memory of the GPU, and `memory.budget_gb` knows nothing of it. With a budget above the limit, Berth may start loads that the GPU has no memory for, so `berth check` and the State page warn. What the operator sees and can do is in [configuration.md](configuration.md), "The GPU limit of macOS".

| Question | Choice | Why |
|---|---|---|
| What comes of it | Only a warning. No load is refused or unloaded for it, and the scheduler is not told of the limit | Nobody has seen whether the limit counts for all programs together or for each by itself. Berth runs several engines side by side, so with the second a budget above the limit could still be right. That is also why the text says that models **may** not get all of the budget |
| How it is read | `sysctlbyname` of the system's C library. Not chosen: running `/usr/sbin/sysctl`, as oMLX does by its source (0.8.9) | It takes no program, no time limit and no text to understand. The call gives a number of 32 or 64 bits, and Berth takes either |
| When it is read | At `berth check`, and each time state is asked for. Not chosen: once when Berth starts, as it was until 2026-12-31; a timer that reads it once a minute, as oMLX does by its source | The warning follows a change without a restart, also when another service sets the limit after Berth has started. The call takes no program and next to no time, and no model request waits for it, so there is nothing to keep |
| The highest value | 95 % of the host's memory, rounded down to whole MiB. No setting for it | oMLX advises no more and warns above (read in its source at 075f658, not run): close to all of the memory, the system can kill the engine while a large model loads. In the report behind it a Mac with 512 GB was stable at 499,712 MiB and crashed at 522,240. The stable value is 95.3 %, so Berth warns about it too |
| What the advice says | Raising (or setting) the limit only up to the highest value, and only when the budget is at most that. Above it only a lower budget. A limit above it is warned of whatever the budget is. When the host's memory is not known, no highest value | Advice that cannot end the warning, or that leads to a limit that is too high, is no help |
| No limit is set (`0`) | Berth estimates the default as three quarters of the memory, and the text calls it an estimate | The setting does not say what the default is. That it is about three quarters is what oMLX's source says. The exact number would need Metal |
| The number in the warning | Rounded down to 0.1 GB | The setting is in MiB and the budget in GB. 102400 MiB are 107.37 GB: rounded up, a budget of the number shown would get the warning again |
| Where the text is made | In `src/berth/memory.py`, for `berth check` and for state, which has it beside the limit | Both say the same, and the UI does not repeat the estimate |
| It cannot be read, or makes no sense | No warning, and `null` in state | It is only shown |

### Sharing the budget with oMLX

Built on 2026-12-24 (issue 60). With `memory_max_gb` in place of `memory_pool_gb`, the loads of an oMLX count in the same part of the budget as those of the one-model engines, up to that maximum. How to set it is in [configuration.md](configuration.md), "Sharing the budget with oMLX".

**Why.** A pool is reserved also while it is empty, so a model can be refused although there is room: with a budget of 20 GB and an empty pool of 8, a model of 15 GB on `llama-server`. **The pool stays the default** and means what it did. An operator can use it to keep two large models from being loaded together, and it keeps what oMLX does away from the other engines.

| Question | Choice | Why |
|---|---|---|
| The setting | One of the two, on the engine. Both, or neither, is an error | They contradict each other: a part of its own, or a share. **Not chosen**: a switch beside `memory_pool_gb`, which would then be a pool on one host and a maximum on another; and one setting for the whole host, because of two oMLX engines one may have a pool while the other shares |
| Is a maximum needed | Yes. It may be all that the pools leave of the budget, and no more | oMLX's own memory guard is a fixed number and has to be above all that Berth loads there. Somebody has to say that number |
| What makes room | Idle loads of any engine that shares the budget, least recently used first, then a drain of busy ones. A load of oMLX's has to fit in the budget and in the maximum, and a load that helps with neither is kept | The rules between one-model engines, which had no maximum |
| oMLX is away | What Berth had loaded there counts, and gives no room: it is not evicted or drained, and one that is being unloaded does not count as room to come. A load that needs its room waits and keeps no turn, so later loads that fit go on. A drain that also needed its room is taken back | It can last for hours. Until then nothing is unloaded in vain, and the other engines have what is left |
| Berth cannot know what oMLX has in memory: a model Berth did not load, no answer since Berth started, or none after a load that failed | The whole maximum counts, as a pool would. When nothing listens at oMLX's address, it has no such model | Other engines would otherwise load into memory that is taken, for example by models from before a crash of Berth. **Not chosen**: counting the sizes oMLX gives, because it gives none for a model that is loading; and ignoring it, as nothing else would notice without `keep_free_gb` |
| oMLX cannot list its models | Its idle loads still make room for other engines | It can unload, only not load |
| oMLX is asked whether it knows a model | The load keeps its turn. Later loads of other engines start in what it leaves, and nothing is unloaded for them before the answer | Room that was made for the load would go to a later one. The answer takes a moment, and at most 30 s |
| oMLX's own rules | They stay. Only its own loads are unloaded for a model with other load settings or for a new model, and only later loads of the same oMLX wait behind that one | They have nothing to do with room |
| `overhead_gb` and oMLX's caches | What oMLX's process takes beyond its loads counts since 2027-01-01, up to the maximum ("Counting what a load uses") | A shared budget would otherwise give that room to others |
| Two oMLX engines that share | Each has its own maximum, and together the maxima may be above the budget | A maximum reserves nothing |
| State | The parts of the budget still add up to it, and the maximum is shown beside them | What the catalog is told as used is the sum of the parts, and stays true |

**Seen on macOS on 2026-12-25** with a real oMLX 0.8.9, `llama-server` and `mlx-serve` in a budget of 16 GB, a maximum of 16 and oMLX's memory guard at 30 GB: three models answered at the same time, an idle model in oMLX was unloaded for one on `mlx-serve`, one on `llama-server` for one in oMLX, and a busy one was drained and finished its answer first. oMLX's process had 0.5 GB before its first model and 0.8 GB after its last one was unloaded, which no size counts.

## Which engine

Issue 80. The order, approved by the owner on 2026-12-23:

1. The workload's engine, else the model default's. What is set in Berth always comes first; the catalog only suggests.
2. An engine whose type is in the model's `suggested_engines` ([hook-contract.md](hook-contract.md), "Inventory") and that serves the model's format and the task asked for. When several do, `default_engine` if it is one of them, else the first in the host config.
3. `default_engine` for the format, unless its type is in the model's `incompatible_engines`: the name is then unavailable, and the reason names the type. A model whose `engines` names only types Berth cannot run, such as `lm-studio`, is unavailable too, and the reason names them. So is one listed for `basalt` or `splash` only, on a host without an engine of the type: for `splash` the reason then names the families Splash runs.

- **`engines` alone never moves a model.** ModelHarbor lists an MLX model for `omlx` when it knows nothing better. Not chosen: leaving out `default_engine` when its type is not listed. A host whose default for MLX is an `mlx-serve` engine would stop serving most of the catalog's MLX models.
- **A suggested engine that cannot use the profile is not passed over.** When it does not allow a setting that the workload or model default gives, the name is unavailable with that reason. Another engine would hide why the suggestion has no effect. Naming an engine in Berth ends it.
- **A loaded model stays where it is** when the suggestion changes, and so does every name that uses that load. The next engine is shown as `next_engine`. Berth looks again with the first inventory after the unload, so a request that comes before it, and a reload by hand, still load the model on the engine it had. An edit of the workload or model default counts at once, as before.
- **A type the user set to Denied** in the catalog is never Berth's own choice (issue 85, decided by the owner on 2026-12-23, and for drafts on 2026-12-24). Berth does not take another engine of the host in place of `default_engine`, not even one of a type in `engines`, because that list alone never moves a model. The user sets another type to Allowed there, or names an engine in Berth, which may also be the one that is ruled out. A model that is loaded on an engine of such a type stays there, as with a changed suggestion, and its names show why they cannot be served once it is unloaded. Which drafts this leaves is in the [hook contract](hook-contract.md), "Which draft".
- **A model for Basalt only** (issue 89) still does not go to `default_engine` on a host without a Basalt engine, unlike one that is listed only for another type that Berth can run.

## Engines that manage themselves

A multi-model engine such as oMLX has behaviour of its own that overlaps with Berth: it loads a model when a request names it, and has its own eviction, memory guard, idle timeout and pinning. Built on 2026-12-22 (issue 10): `src/berth/omlx.py` talks to oMLX, `src/berth/engines.py` puts all engines behind the interface in `src/berth/instance.py`. [omlx-check.md](omlx-check.md) is the check with a real one; what it showed is in "What oMLX does".

| Question | Choice | Why |
|---|---|---|
| Who may use it | Berth is its only client, and loads a model before it forwards a request for it | The engine then never loads by itself, and Berth's memory count is right |
| Which model it is | Its real folder: links followed and each name as it is on disk, worked out when Berth checks the entries, at start and at each edit. The engine's list is searched for that path, then for the registered one. Requests carry the engine's own name for it | The engine names a model after its folder only, and for two folders of one name takes the first. Following a link again when loading could reach a folder Berth has not checked |
| A model for another task | Refused with the reason, before loading. A model type Berth does not know is let through | An embedding model would load and then fail every chat request |
| Seeing changes | Berth asks what is in memory every 2 s, every second while the engine is away, once right after a failed load, and whenever the catalog reads state | The engine tells nobody when something changes |
| A model Berth did not load, from before it started or loaded by something else | Unloaded once nobody uses it. Until it is gone Berth loads nothing new there; what it has loaded goes on answering | It takes memory of the pool, or of the shared budget, that is not counted ("Sharing the budget with oMLX"). Taking it over instead would mean trusting settings Berth did not choose |
| A model of Berth's that something else unloaded | The load is forgotten and those who wait get `502`. The next request loads it again | As when an engine instance ends. Loading at once could go on for ever against, say, the engine's own memory guard |
| Short of memory | State and the State page show `soft` or `hard` while the engine says so, and `hard` is an event. A missing field or another word is no level. Nothing is decided by it (issue 191) | From `soft` on the engine begins no new request, and in Berth such a request only looks slow. Acting on it is not built |
| The engine is away: no answer, or it refuses Berth's key | Requests are held up to the hold limit, and nothing is loaded, unloaded or evicted there. When it is back with its models gone, they are loaded again for the requests that wait and for resident marks | It was most likely started again by the service manager, which takes seconds |
| A load that fails because the engine goes away meanwhile | `502`, and no other try before the next request | A model that crashes the engine must not do so again and again |
| Its own settings | Read, and shown as a problem in state, in the UI and once in the log. **Berth changes none of them but those of a model it is about to load**: its four draft settings ("Drafting on oMLX" below) and the options of the profile that are load settings ("Engine options on oMLX"). Beside them it keeps profiles of its own there ("Request settings on oMLX") | They belong to whoever installs the engine. What they have to be is in [configuration.md](configuration.md), "Setting up oMLX" |
| Rescans | Only when the engine does not list a model, or remembers that its load failed, and only while nothing is in memory there. For a model of the catalog's that the engine does not list, Berth unloads what is there first: see "Emptying oMLX for a new model". Otherwise the request fails and says so | A rescan unloads every model. **Berth alone has an oMLX behind it rescan**: the owner decided on 2026-12-22 that ModelHarbor never does (its [issue 242](https://github.com/cmacnichol/ModelHarbor/issues/242)). Its agent goes by `front_door:` on the oMLX entry in its own configuration. Without that it still rescans an idle oMLX by itself, and a load that Berth starts at that moment is lost |
| A load that fails | The reason says that it had failed **before** only when Berth has seen that, since the last rescan or start of the engine, and no setting that the engine loads with has changed (issue 119). Berth remembers it by itself, and knows those settings by a list of names in `src/berth/omlx_options.py`. Others, such as `max_context_window`, do not make the engine try again. When nothing else is in memory there, it has the engine rescan and tries once more before it gives up | The engine gives `409` to the load that fails and to each later one that it refuses. Only its text tells them apart, and Berth does not go by texts. The price: the first failure after a restart of Berth is reported as new, also when the engine had it from before |
| What the engine says about an error | Not shown and not logged. Berth gives a reason of its own | It can hold paths |
| Its key | One that Berth keeps itself ("Keys that Berth keeps"). Added to each request that is forwarded | The engine wants a key for inference too |
| Stopping Berth | Its models are unloaded, for up to 10 s. The engine's process is left alone. What is left after a crash, or was still loading, is unloaded at the next start | oMLX's memory is Berth's to fill |

**Emptying oMLX for a new model.** The catalog can put a model on the serving tier at any time, and oMLX finds it only with a rescan. The owner decided on 2026-12-22 that Berth may unload idle models for that, and never a resident one. Not chosen: failing the request until oMLX happens to be empty, which leaves a new model to whoever unloads the others by hand.

- **Berth asks first.** Once the files are ready and before it makes any room, it asks the engine whether it lists the model and its draft. So nothing is unloaded for a load that cannot start.
- **The new model waits its turn.** Idle models are unloaded at once if nothing else is in the way. Busy ones are drained at once and finish their answers first. New requests for them are held and load them again afterwards. Nothing that came later is loaded there before the new model, except a resident one.
- **A resident model stops it**: the request fails at once with the reason, and no other model is unloaded.
- **One rescan does for all** new models that wait then. After each start in that engine, whether it worked or not, and when the engine is back after being away, Berth asks again about those that wait.
- **A rescan in vain is remembered**: when oMLX does not find the model or its draft, later requests for the same files fail at once with that reason, and nothing is unloaded for them. Else a model outside oMLX's own folders would empty it with every request. It is tried again once prepare gives other paths or another revision, or has said "preparing" before it said "ready"; with another draft; once nothing is in memory there anyway; or after a restart of Berth. The list is always asked first, so a restart of oMLX, or a rescan somebody else started, needs no rule: a model it found is simply there.
- Only with the catalog source. With the local one the user puts the files there and can unload the models too.

**When oMLX cannot list its models** (issue 43). One broken model folder is enough: the list then fails for every model, while loaded models go on answering and every other call works. Seen on the inference host with 0.8.6rc2, where a folder of links had lost its files, for at least 35 minutes. Nothing can be loaded meanwhile, because Berth finds a model in that list.

- **No model is unloaded or drained for a load.** Berth asks for the list before it makes room, with both model sources, and every 2 s while a load waits. In the 2 s between two such questions a model can still be unloaded for a load that then fails. A list that does not come within 30 s, or that Berth cannot read, counts as failing too.
- **Requests for a model that is not loaded are refused at once**, with `503`, `Retry-After` and the reason (decided by the owner on 2026-12-22). Not chosen: holding them, as when the engine is away. That is over in seconds, but this lasted far longer than any hold, so clients would mostly wait 120 s for the same error, and the LLM gateway can use a fallback only after it. The price is that a short failure refuses a request that a hold would have saved.
- **One rescan for each failure**, once nothing is in memory or being loaded there (decided on the same day): a rescan leaves a folder without `config.json` out. Requests wait for it and are refused only if it does not help. They wait from the moment the last model is gone (issue 118), although Berth asks for the rescan only when it next asks for the list, up to 2 s later. There is no other one until the list has worked again, and no model is unloaded for it. An idle unload, or one by hand, makes it possible. Not chosen: no rescan, which leaves the list failing until a person or a restart of oMLX mends it, though a rescan can; and one again and again, which costs oMLX the scan each time and helps no more than the first.
- **A resident model that is not loaded** waits and is loaded once the list works. A reload by hand is refused, because the model would not come back; so it is while oMLX has a model that Berth did not load.
- State and the log say it. Without a request Berth finds out within a minute, and it asks a failing list again every 10 s.

Two loads of one model there can differ in `task` and in the draft. A real oMLX uses a model for one task, so in practice it is the draft that makes them take turns.

### Drafting on oMLX

Built on 2026-12-22 (issue 1): `src/berth/omlx_drafts.py` has the rules and `src/berth/omlx.py` carries them out. Run with a real oMLX and both kinds of draft ("What oMLX does").

oMLX has no draft in the call that loads a model. It is a saved setting of the model, so Berth can only choose the draft for each load by changing that setting. **The owner decided on 2026-12-22 that Berth may, within these limits:**

- Four settings and no others: `dflash_enabled`, `dflash_draft_model`, `vlm_mtp_enabled` and `vlm_mtp_draft_model`. On 2026-12-23 the owner allowed others, when a profile gives them in `options`: "Engine options on oMLX".
- Only for a model Berth is about to load, while that model is not in memory, and only those that differ from what the load needs.
- A plain load turns both switches off. The draft that is named there stays named.

oMLX saves them for good, so they replace what was set there by hand. An oMLX profile that is applied to the model may be detached or updated by it.

Not chosen:

- **The operator sets the draft in oMLX and Berth only checks it.** A model could then have a profile with drafting or one without, not both.
- **No drafting on oMLX.**
- **oMLX's own profiles, exposed as models of their own.** They cannot be loaded with the load call, only by a request, and then oMLX loads by itself. For request settings that is no obstacle: "Request settings on oMLX".

| Question | Choice | Why |
|---|---|---|
| Which kind of draft it is | What oMLX lists for the draft: a DFlash draft, or one whose `config_model_type` ends in `_assistant` or `_mtp`, for VLM MTP. The draft therefore has to be in oMLX's model folders. Any other model is refused as a draft | Berth opens no model file |
| Is the draft used? | Before the load: the model has to take that kind of draft, and oMLX's answer to the change has to show it. After the load: the settings are still so, `drafter_error` is `null`, and the model as oMLX lists it now passes the same rules as before the load. Otherwise the model is unloaded and the load fails with a reason | oMLX answers `200` to a load that left its draft out. Never a plain load instead |
| An oMLX older than 0.8.8 | Drafting is refused, with that reason. Plain loads work | It says only in its log that a draft was left out |
| A model that something else brought into memory with other draft settings, just before the load | Unloaded first, once nobody uses it | oMLX would unload it for the change, and Berth's limits forbid the change |
| oMLX could not start a vision model as one and runs it as text only | A load whose draft does not work with that fails with the reason, and the model is unloaded. Later ones fail before loading, until oMLX has rescanned its model folders. Berth asks for no rescan for this. A plain load goes on, and so does one with a DFlash draft that works with the model as text too | oMLX remembers the change and reports it only as another type of the model. To try again by itself would load the whole model in vain for each request. A plain load answers text as before |
| SpecPrefill is on for the model in oMLX | The load fails with the reason, also a plain one. Turned on later, it is shown as a problem | It loads a second model that Berth does not count, and changes answers. Berth may not turn it off |
| Lightning MTP is on for the model in oMLX | A plain load goes on, and it is shown as a problem. A load with a draft fails with the reason | It drafts with parts of the model's own files, which are counted, and oMLX turns it on by itself for models that have them. oMLX refuses it together with a draft |
| The draft settings are changed by hand while the model is loaded | Shown as a problem. A change of the DFlash settings makes oMLX unload the model, which Berth sees | |

**What Berth cannot see**: oMLX may answer a single request without its draft, for example because of the request's sampling settings. A draft that fails is found only after the whole model has loaded, and each new request tries again.

### What oMLX does

**Read in its source and documentation on 2026-12-22**, and run once (below the table), at 0.8.8, the newest release, and compared with 0.8.5, which is what the provisioning record names, and 0.8.6rc2. They agree on the endpoints Berth uses, except where it says so.

| Question | Read |
|---|---|
| Keys | One main key, as `Authorization: Bearer`. The endpoints under `/admin/api/` take it too, but not its sub-keys, except for the load. Inference needs a key unless that is turned off. A wrong one gets `401` |
| Which models there are | `GET /admin/api/models`: `id`, `model_path`, `model_type`, `loaded`, `is_loading`, `engine_type`, `config_model_type`, and `settings` once any was saved for the model. From 0.8.8 also `is_dflash_draft` and `drafter_error`. The `id` is the folder's name. A folder added later is not seen before a rescan |
| When that list fails | For all models at once, with `500`, when one folder has weight files by name but no readable `config.json`: `transformers_engine_problem` reads it without handling that. A scan takes only folders that have a `config.json`, so it leaves a folder out whose file is gone, or is a link to nothing |
| Load | `POST /admin/api/models/<id>/load` answers when the model is loaded. `404` unknown, `409` already loading, **has just failed** or **failed before**, `507` too little memory, `500` a failure that it does not remember. With 0.8.9, cut-off weights got `409` at the first load and at every later one (seen on 2026-12-25). It tries again after a rescan, or once a setting it loads with is changed. Loads run one at a time. A caller that leaves does not stop one |
| Unload | `POST /admin/api/models/<id>/unload`: `200` when it was idle. `202` when it is busy, and then **its requests are aborted**. `400` when it is not loaded, which is also the answer while it is still loading |
| What is in memory | `GET /admin/api/activity`: each model loaded or loading with `active_requests`, `waiting_requests` and `idle_seconds`, which is exactly 0 while it is in use. Its source calls this cheap enough to poll |
| Ready | The load's answer, checked against `loaded`. `/health` speaks for the process, not for a model |
| Rescan | `POST /admin/api/reload` unloads every model, forgets failed loads, reads its settings and folders again, and loads pinned models. The unloading is not needed for the scan: it happens in `_apply_model_dirs_runtime`, before `discover_models`, which itself keeps models that are loaded or loading. But only a download or a delete made through oMLX reaches that without the unload, and Berth must not use those. A gentler rescan would be a small change in oMLX itself |
| A request for a model that is not loaded | Loads it |
| Idle timeout | One for all (off by default) and one per model |
| Memory guard | On by default. Unloads idle models, least recently used first, from a soft limit below its ceiling, and aborts requests at the hard one. With a tier the ceiling follows the free memory; with a number of GB it stays. When it is off, its status still says `enabled`, with limits of 0. `/admin/api/activity` gives the level as `memory_pressure.pressure_level`: `ok`, `soft` or `hard`. Any level but `ok` pauses the admission of requests, and with no enforcer running it says `ok`. Read in the source at 075f658 (the same in 0.8.9), not run |
| Pinned models | Loaded at start and at a rescan, and spared by the guard and the idle timeout |
| Single model mode | From 0.8.6rc2. Every load unloads all others |
| Parallel requests | One limit for the engine, 8 by default, applied for each model. More wait inside it |
| Settings per model | Changing one that is used at load time unloads the model once its requests are done, and does not load it again unless it is pinned |
| A streamed answer | `200` at once. Before the prompt is read come an empty chunk, unless keepalives are set to comments or off, and on chat a chunk with only the role. On `/v1/responses` they are `response.created`, which repeats the client's tools and can be long, and `response.in_progress`. The keepalive comes again every 10 s. Berth counts none of these as the first output |
| An answer that is not streamed | After 2 s, `200` and spaces. An error after that is only in the body |
| Client leaves | Streamed: stopped. Not streamed: noticed within 1 to 2 s and stopped, except rerank, which goes on. From 0.8.8 a client that reads nothing for 60 s counts as gone |
| Kinds of draft | **DFlash**: `dflash_enabled` and `dflash_draft_model`, for some model types; without a name, a draft in the model's own `dflash` folder. **VLM MTP**: `vlm_mtp_enabled` and `vlm_mtp_draft_model`, for a model with the engine type `vlm`. **SpecPrefill**: `specprefill_enabled` and `specprefill_draft_model`, a small model that picks which parts of a prompt are read. **Lightning MTP**: `mtp_enabled`, with parts of the model itself; on from the start for a model that has them. A draft is given by its path or oMLX's name for it |
| Changing them | `PUT /admin/api/models/<id>/settings`. Only the fields that are sent change, `null` clears one, and an unknown one is refused. The answer has the settings as they are now. `400` for a draft the model cannot take or a setting that conflicts, `422` for a draft without `config.json`, `404` for an unknown model. For a diffusion model the switches stay off and the answer is still `200` |
| What does not go with a draft | With DFlash: Lightning MTP. With VLM MTP: DFlash, SpecPrefill, Lightning MTP, KV cache compression, and penalties or a grammar set for the model. With either: a LoRA adapter and expert offload |
| A change under a loaded model | Any DFlash field that is sent, or a change of the VLM MTP ones, unloads the model once its requests are done |
| An applied oMLX profile | Detached when the change contradicts it. Otherwise the new settings are added to it |
| A draft that cannot be used | The load answers `200` and the model runs without it. From 0.8.8 `drafter_error` says so, until the model is unloaded; before that only the log. Not even 0.8.8 says so for a model of a type or engine that takes no draft, or that runs in another program or on several machines |
| A vision model that does not start as one | Loaded again as text only, unless its type exists only as a vision model, and the load answers `200`. Its `model_type` becomes `llm` and its `engine_type` `batched`, also after it is unloaded, until a rescan. A VLM MTP draft is then left out, and so is a DFlash draft for a type such as `gemma4` that takes one only as a vision model; `drafter_error` stays `null`. The same in 0.8.5 and 0.8.6rc2 |

**Seen on 2026-12-22** with [omlx-check.md](omlx-check.md), on macOS 27.2 on Apple silicon with oMLX 0.8.8, with two MLX chat models (8-bit and 4-bit, 19 and 26 GB) and an MLX embedding model. Everything in the table above that the check touches held. Also:

| Question | Seen |
|---|---|
| A body not marked as JSON | `422`, "Input should be a valid dictionary", and **oMLX logs the whole body, prompt included**, as a warning. `curl -d` sends `application/x-www-form-urlencoded`, for example. Berth therefore always sends `application/json`, whatever the client sent. **A wrong message in a proper JSON body still ends up in oMLX's log**: it writes down the part it cannot use of any request it refuses with `422`, and Berth does not check requests (issue 33). `llama-server` does not look at the type |
| Sizes | `actual_size` against Berth's estimate with an overhead factor of 1.15: 28.7 GB against 32.2 and 21.3 against 23.6 for the chat models, but **2.38 GB against 1.39** for the 0.6B embedding model. Since then an estimate can have a fixed part: "The fixed part of a load's size" |
| Parallel requests | With 2 in Berth's profile: 2 active in oMLX and 1 queued in Berth, never more than 2 active |
| Client leaves | Streamed: free in 0.3 s. Not streamed: oMLX stopped at once, and Berth freed the place about 1 s later. While a prompt of about 30,000 tokens was read, which took 10 s: active in oMLX all that time, stopped 0.2 s after the client left, and only then unloaded |
| Unload after a very long prompt | After a client left a prompt of about 160,000 tokens, the unload took about 16 s. Berth waits 10 s for it, logs one warning and tries again; the memory counts as used until the model is gone, and the next load went ahead then |
| Unload and load from outside | An unload was out of Berth's state in 1.7 s, and the next request loaded the model again. A load from outside is put beside Berth's model whatever Berth's pool; Berth unloaded it 2 s after it had loaded |
| Away | Berth logs it, requests wait, and are answered once oMLX is back; it starts in 3 s. Meanwhile Berth's state still showed its model as loaded. Since 2026-12-23 it says `unknown`, as `/v1/models` does ("How loads are scheduled", issue 36) |
| Stop | Berth's stop let the running answer end and left oMLX running, with no model |
| Its own files | Options given on its command line are saved in `settings.json` under `--base-path` and apply to later starts. It also finds models in the Hugging Face cache of its `HOME`, and writes `~/.omlx/bin` there whatever `--base-path` says |

Drafting, on the same day: refusals with the same two chat models, neither of which is a draft for the other, and drafting itself with an 8-bit MLX model of 60 GB and a DFlash draft of 0.5 GB:

| Question | Seen |
|---|---|
| What oMLX lists | Every model has `drafter_error`, `null` here. `mtp_enabled` is on from the start for the 4-bit model, which has heads of its own, and off for the other. An MLX DFlash draft on the host has `is_dflash_draft` true |
| A plain load | Both switches off, and `draft` is `null` in state |
| A draft that is an ordinary model | `502` with the reason and no path, each time, in under 0.6 s. The plain load of the same model had been unloaded for it, so the next plain request loaded the model again, in 3.5 s |
| The same during a running answer | It waited. The answer was complete, and only then was its model unloaded |
| Lightning MTP on | With a draft: refused with that reason. Without one: loaded, and shown as a problem in state. One answer of 600 tokens, counting in words, ran at 100 tokens/s with it on and 22.5 with it off |
| SpecPrefill turned on under a loaded model | A problem in state after 58 s, `502` at the next load, and an answer once it was off |
| A load with its draft | Berth set `dflash_enabled` and `dflash_draft_model` and nothing else. oMLX's log says that the drafter was attached, and how many of its tokens were accepted. `drafter_error` stayed `null`, and state shows the draft |
| Speed, plain and drafted | 600 tokens of counting in words: 116 and 161 tokens/s. 600 tokens of an essay: 116 and 133. A count of 1568 tokens: 115 and 296, both of the same length |
| Size with the draft | `actual_size` 60.8 GB, 0.4 more than without it, against an estimate of 69.5 |
| Back to plain | Loaded anew with `dflash_enabled` off. The draft's name stays in oMLX's settings, unused |
| Switching during a running answer | In both directions the answer was complete, and the settings changed only after it had ended |
| The time a switch takes | From plain to drafted about 5 s, **from drafted to plain about 13 s**. oMLX expects the draft's estimate to come free as well, waits 6 s for it in vain ("Settle barrier timed out", 56.28 of 56.54 GB) and then cleans up by force. That is 9 s, just under the 10 s after which Berth logs a slow unload |

**Seen on 2026-12-25** with oMLX 0.8.9, on macOS 27.2.1, with a small chat model (1 GB), a chat model of 3.6 GB with its Gemma assistant, and an embedding model. What was seen with 0.8.8 held. New:

| Question | Seen |
|---|---|
| A load that fails | With cut-off weights: `502` twice, without a path. A folder with empty weights or a `config.json` of `{}` is not listed at all. While another model was loaded, the reason spoke of an earlier failure that there was not (issue 119) |
| A VLM MTP draft | Works: Berth set `vlm_mtp_enabled` and the draft, 88% of the drafted tokens were accepted, and a plain load turned it off again. With the draft 2.76 GB, 5.54 reserved |
| A draft that cannot be used | A DFlash draft for another model, and one with cut-off weights: `502`, "cannot use its draft and loaded it without; its own log says why", and no model left in memory |
| Two loads of one model, 3 requests for each at once | All six were answered, with one switch between the drafts |
| Engine options | Written, put back, put back after a restart of Berth, and left alone where the setting had been changed by hand meanwhile. An unknown one gives `502` with its name |
| A list that fails ("When oMLX cannot list its models") | A folder that lost its `config.json` while oMLX ran made the list fail with `500` for all models. New loads were refused at once with `503`, `Retry-After` and the reason, loaded ones went on answering, and none was unloaded. After the last unload one rescan repaired the list. For up to 2 s before it, requests were still refused (issue 118) |
| Models that are not Berth's | State named them with their paths, also one whose load Berth had given up while oMLX went on with it: there was no moment without it. Until Berth's next look, up to 2.7 s, oMLX loads a model again by itself that was unloaded from outside |
| A pool and the whole process | With two long prompts at once oMLX's process had 5.2 GB for a small model, in a pool of 4 and with a memory guard of 20. The pool limits what Berth loads, and only the guard limits what oMLX takes |

**Requests under a profile's name** (issue 132), seen on 2026-12-26 with oMLX 0.8.9 on macOS 27.2.1, without Berth. oMLX can keep named sets of settings for a model, its profiles, and answer under `<model>:<profile>` when one is made with `expose_as_model`. The models were a Gemma 4 chat model of 3.6 GB that reads pictures and can think, the same one loaded as text only, and its Gemma assistant as a draft. Loads were counted in oMLX's log.

| Question | Seen |
|---|---|
| Is the model loaded again? | **No.** One load call, then requests in turn under the model's own name and up to seven profiles, with both engine types: no other load. Two running requests under two profiles were active together, each with its own settings |
| Which settings act | Each of `temperature`, `max_tokens` and `enable_thinking` changed the answer under the profile's name and not under the model's own |
| Which settings load it again | None of these, one by one: `temperature`, `top_p`, `top_k`, `min_p`, the two penalties, `force_sampling`, `max_tokens`, `enable_thinking`, `preserve_thinking`, the thinking budget, `reasoning_parser`, `cache_reasoning_output`, `max_tool_result_tokens`, `chat_template_kwargs`, `forced_ct_kwargs`, the guided grammar and `gpu_power_limit_w`. `max_context_window` only above the model's own context, and only for some types: `qwen3_5` was loaded again for it. KV cache compression, which is used at the load, did it every time, there and back |
| A profile that needs another load, while a request runs | `409` at once, "is busy". The running request goes on |
| Who wins | The request, then the profile, then the model's saved settings. With `force_sampling` in the profile, its `temperature` wins over the request's; `max_tokens` never does. By the source it forces `temperature`, `top_p` and `top_k` and nothing else, and the keys named in `forced_ct_kwargs` win over the request too (read, not seen) |
| A setting that the profile leaves out | The model's saved one is used. `null` in a profile is dropped, so a profile cannot unset anything |
| The model is not loaded | A request under a profile's name loads it, in 3.3 s |
| A profile is changed or deleted | A request that was already answering kept its settings to the end. The next one has the new settings, or gets `404` for a deleted name. By the source, a chat request whose prompt is still being prepared looks again after that: it gets the new sampling settings and `max_tokens`, or for a deleted name oMLX's defaults without an error (read, not seen) |
| oMLX's setting `model_fallback` is on (off by default) | **A name of a profile that does not exist gets `200` from the default model**, here even for another model's profile. The answer has the name that was asked for, so only oMLX's log tells |
| The lists | `/v1/models` and `/v1/models/status` list each such profile as a model. `/admin/api/models` has it inside its model, as `exposed_profiles`, and `/admin/api/activity` counts its requests for the model. A profile made without `expose_as_model` cannot be asked for. `GET /admin/api/models/<id>/profiles` has all of one model, also those |
| Endpoints | Chat, completions and responses, streamed or not: all use the profile |
| With a VLM MTP draft | The draft was used under profiles with a `temperature`, thinking or a thinking budget. **A penalty or a guided grammar in the profile loads the model again without its draft**, in about 5 s, and says nothing. A penalty in the request leaves the draft out for that request only |
| Pictures | Read as under the model's own name |
| Names | A second profile of the same name gets `409`, a name with a space or a capital `400`, an unknown one `404` when it is deleted |
| A rescan and a restart | Profiles stay. They are in `model_profiles.json` under `--base-path`, and nothing of them is left there or in the usage numbers once they are deleted |
| Applying a profile on oMLX's page | Writes its settings into the model's own, where they act on every name. **It also clears every other setting of this kind that was saved for the model**: with a profile of only `max_tokens`, a saved `temperature` was gone, and it did not come back when `max_tokens` was set back. By the source these are the request settings, `max_context_window` and `gpu_power_limit_w` |

**The same with Berth's own profiles** (issue 133), seen later that day with the same versions and the steps in [omlx-check.md](omlx-check.md), "Request settings". The models were the Gemma 4 one and a `qwen3_5` one of 1 GB, and oMLX's admin API stood in for its page.

| Question | Seen |
|---|---|
| Does oMLX give a setting back as it was sent? | Yes, each of the 19, one profile for each, with no other load. It refused a `reasoning-parser` that it does not have, and took four of those it lists |
| What does the first request lose? | 1 to 2 ms when the profile has to be made or compared, once 15 ms. Later ones lose nothing |
| Five names, two requests at once, an edit under a running request | One load. Each answer had its own settings and its own name |
| The alias gets other files while its model is loaded | The profile stayed for 14 s of requests, and none was made again |
| A resident name with a value that oMLX refuses | `503` with the reason for that name. The others kept the load |
| `model_fallback` is turned on | Seen by Berth after 4 s. That alone loaded nothing, and the names then took turns with the right settings. One load after it was off |
| oMLX restarts | A request that waited was answered with its settings, after Berth had loaded the model |
| A profile is changed, deleted or renamed by hand | A changed one acted at once and was put right within 1 s. A deleted one was made again. With a renamed one the names took turns |
| A profile is applied by hand | A problem after 1 s. With the workload gone, it and the profile were still there after a minute. Once `max_tokens` was set back, the problem went in 8 s and the profile in 40 s |
| Request settings that an earlier Berth had saved for the model | Put back at the next load |

Not run: a DFlash draft with profiles. Anthropic's Messages API took a profile's name, but its requests have to give `max_tokens`, so that did not show whether the profile was used.

**oMLX keeps the text of `/v1/responses` requests**, seen on the same day: the messages and the answer of each are in a file under `cache/response-state`. By its source it keeps the last 1,000, and none for a request with `store: false`.

Not run: rerank, a load that the memory guard stops, and a model that needs the compatibility tokenizer.

## What the LLM gateway does with Berth's answers

Seen on 2026-12-25 with `tests/gateway_trial.py` (issue 13): a throwaway gateway of the version in use, with its own limits, on Windows with Docker. Behind it were a real Berth with a fake engine, and that engine alone. The cases of up to 60 s ran twice with the same result, except one connection that failed the first time. What its source says is in the [research](research/2026-12-18-llm-gateway-manifest.md). **Run again on 2026-12-27**, with version 6.31.1 as before: the results were the same. The second table and the list after it are from that day (issues 13 and 147).

| Question | Seen |
|---|---|
| How long it waits for an answer | 180 s for each attempt (`PROVIDER_TIMEOUT_MS`), then the client gets `504`. For a stream the limit ends with the status: one that went on for 210 s came through whole. **For an answer that is not streamed it covers the hold, the load and the whole answer** |
| A stream that is silent after its `200` | `502` after 15 s (`STREAM_WARMUP_MS`). **One comment line within the 15 s is enough**, and comment lines reach the client. The first one after 20 s is too late |
| Silence in the middle of a stream | After 180 s (`STREAM_IDLE_TIMEOUT_MS`) the client gets an event with the error `stream_idle_timeout`. Comment lines every 10 s kept a stream open for 210 s |
| Berth's `503` and `502` | The client gets the status at once, with a text of the gateway's own. **`code`, the reason and `Retry-After` are lost.** The gateway does not try again by itself |
| Berth's `400` and `404` | Passed on with `code` and the message |
| A route of the gateway with a fallback | Any error from Berth, a time limit, or an answer that breaks off before the client has any of it: the fallback is asked at once. When that fails too, the client gets the status of the first. Once a part of the answer is sent, there is no fallback |
| An answer that breaks off | In a stream that has begun, an event with the error `stream_interrupted`. Otherwise `503`, or `502` for a stream that ends right after its `200` |
| A client that leaves | The gateway closes its request to Berth at once, streamed or not, also while Berth holds it. Once, on a busy computer, a client left before the gateway had passed its request on, and that request then ran to its end with nobody waiting. In 284 later tries it did not happen again |
| The three limits raised, in a run of its own | 210 s came through in every case. **After 300 s in which nothing came, the gateway gave up all the same**, with `503`, or `stream_interrupted` in a stream that had begun. None of the three settings changes that |

What follows for Berth:

- **The hold limit of 120 s fits.** After a hold that long, 60 s are left for the answer when it is not streamed. A longer hold limit needs a higher `PROVIDER_TIMEOUT_MS`, and one near 300 s or above is of no use behind the gateway.
- **Berth sends no status until the engine answers**, never an early `200`, because the 15 s begin with it.
- **A long prompt on `llama-server` needs `--sse-ping-interval` below 15**, such as 10: it sends `200` before it processes the prompt, and its default of 30 s is too late ([configuration.md](configuration.md), "The `llama-server` support profile"). oMLX sends something every 10 s and `mlx-serve` every 5 s.
- **`Retry-After` helps only clients that call Berth directly.** For the others a fallback on the gateway's route is the way.

**When a request is stopped by hand, or the host is reserved** (issues 126 and 147), with a real Berth that did both through its management API:

| What Berth does | Route without a fallback, or the model named directly | Route with a fallback elsewhere |
|---|---|---|
| `400` with `request_stopped`: nothing was sent yet, or the answer is not streamed | The client gets the same status, `code` and message at once | **The fallback is asked at once.** The client gets a whole answer and does not learn of the stop |
| The connection cut after only the status, or the first spaces of an oMLX | `502` for a stream, `503` for one that is not, with a text of the gateway's own | The fallback is asked at once |
| The connection cut after some output of a stream | An event with the error `stream_interrupted` | The same event. No fallback |
| `503` with `host_reserved` | `503` at once, with a text of the gateway's own. **Neither `code` nor `Retry-After` arrives**, so the client cannot tell a reserved host from any other `503` | The fallback is asked at once |

- **Neither has an effect on later requests.** The same model, asked for again right after the stop, or after the end of the reservation, was answered by Berth each time.
- **So a stop frees this host, but on a route with a fallback the client still gets an answer**, from elsewhere and perhaps for money. Berth cannot prevent that: any error does it. To end the request for good, end it at the client.

**What else matters behind the gateway.** The trial repeats what is about a `401`, the kept text and `/v1/responses`. The rest was tried by hand, once or twice:

- **A `401` from Berth lasts.** The client gets it with its `code`. From then on the gateway refuses that model with that key by itself, without asking Berth, and still did 2 s after Berth had accepted the key. After 310 s it asked again; by its source the time is 5 minutes. Other models with the same key were not affected, and another key given to the gateway worked at once. So Berth has to know a new inference key before the gateway uses it, and the old one stays in Berth's file until then.
- **Its limit of 10 requests at once** (`MANIFEST_CONCURRENCY_MAX`) counts all its keys together, and also the requests that Berth holds. The next one gets `429` from the gateway, also for another model, and Berth never sees it.
- **"Autofix" sends prompts out.** When it is on for a key of the gateway, a `400` from Berth makes it send the whole request to a service of its maker, and ask Berth again with what comes back. That was seen with a stand-in for that service. A request that had been stopped by hand was answered after all, by the same model. `503` does not start it; by its source `404` and `422` do. (The research had read that it calls no outside service.) A new key on a gateway that somebody runs themselves has it off. It has to stay off for private requests.
- **It keeps the text of requests and answers** for each key that was made without turning that off, by its source as encrypted files. A search for a text finds nothing, so look at the setting of the key. With it off it kept none.
- **Its answer to a name that it does not know is a `200`** whose text is an error of its own, with `manifest` as the model. So was its answer to a made-up key. So look at the model's name in an answer before taking it for Berth's.
- **Every key of the gateway can use Berth** once it is a provider there, by the model's name, also a key with a route elsewhere. And a provider that is added later is on for every key. It can be turned off for each key, except where the key's route uses it.
- **`/v1/responses` comes to Berth as `/v1/chat/completions`.** The client gets the answer in the form it asked for.

## Transport

Chosen on 2026-12-22 (issue 3): **`aiohttp` for both the server and the calls to engines**. The code is `src/berth/forward.py`, `src/berth/model_field.py` for the request and `src/berth/answer_model.py` for the answer.

Three pairs ran the same checks against a fake engine on plain sockets, on Windows 11 with Python 3.12.13, all in one process. Versions: aiohttp 3.14.5, httpx 0.29.0, Starlette 1.11.2, uvicorn 0.58.0 with httptools. Other servers and clients were not tried. The times are from one run and only show the order of size.

| Check | aiohttp, both sides | Starlette on uvicorn, httpx | Starlette on uvicorn, aiohttp client |
|---|---|---|---|
| First chunk arrives while the engine is still answering | Yes | Yes | Yes |
| No status before the engine answers (6 s) | Yes | Yes | Yes |
| Engine's `400` and `503` passed on with `Retry-After` and body | Yes | Yes | Yes |
| Engine gone before an answer: `502`, asked once | Yes | Yes | Yes |
| Engine cut off in an answer: the client's connection is cut too | Yes | Yes | Yes |
| Client leaves while streaming: engine request closed | Yes | Yes | Yes |
| Client leaves before the answer starts: engine request closed | Yes, with one setting | Only with a disconnect watcher of our own | Only with a disconnect watcher of our own (not run without it) |
| A client that does not read stops the engine sending | After 1.7 MB | After 1.0 MB | After 1.8 MB |
| 200 streams at once | Yes | Yes | Yes |
| 20,000 small events | 24 ms | 142 ms | 29 ms |
| One small request | 1.2 ms | 7.3 ms | 1.4 ms |

All three can do the job. aiohttp on both sides is one dependency instead of three, and a request nobody waits for any more is cancelled without code of ours, whatever it is waiting for.

What the code relies on, because aiohttp's defaults differ:

- **A client that leaves cancels its handler** (`handler_cancellation`). Anything that must outlive the client, such as a load or a copy, therefore runs in a task of its own.
- **No total timeout** (the default is 5 minutes); only connecting is limited. An engine that hangs holds the request until the client leaves. A measurement has no client, and a limit of its own instead: "Why Berth measures how fast a model answers".
- **No connection limit** (the default is 100) and **no reuse of engine connections**: `llama-server` closes an idle one after 5 s, and a request sent on a closing connection cannot safely be sent again.
- **Requests up to 128 MB** (the default is 1 MB, too small for images).
- **Answers are not decompressed**, and redirects are not followed. The engine is asked for `Accept-Encoding: identity`, whatever the client sent, because Berth has to read the answer.
- **The `model` value is replaced in place**, and every other byte of the body stays. A body with two top-level `model` fields gets `400`: Berth and the engine might read different ones. A compressed request is forwarded decompressed.
- **An answer that is cut off** closes the client's connection after what has come was sent, and without the end a whole answer has.
- **`Authorization` and `X-Api-Key` are not forwarded**: they can hold Berth's inference key, and `llama-server` reads both.

`uv run pytest` checks this against the fake engine, except the total timeout, redirects and connection reuse. `tests/test_real_llama_server.py` repeats the main ones with a real engine when `BERTH_TEST_LLAMA_SERVER` and `BERTH_TEST_CHAT_MODEL` are set to the program and a GGUF chat model.

### The model's name in an answer

Decided by the owner and built on 2026-12-23 (issue 47). What a client gets is in [http-api.md](http-api.md); this is how and why.

- **Seen with a real `llama-server`** on 2026-12-23, on Windows, CPU only, with LM Studio's llama.cpp 2.27.1 runtime: chat, completions and responses, streamed and not, all had the client's name, where the engine gave its own.
- **Always, without a setting.** A client has no use for the engine's name, so a setting to turn this off, the option not chosen, would only be one more thing to get wrong. Which model answered is in the header `Berth-Alias` instead.
- **Found by a JSON scan and replaced in place**, as in the request. Text the model wrote can look like the field, so searching for the characters would change answers. All values of the field are replaced, whatever they are, also `null`. An answer or event that is not one JSON object is passed on as it came. Text in it that is not valid UTF-8 is no reason to leave the name.
- **A streamed answer** is held for one event at most: from its first `data` line to the empty line that completes it. Comments and other lines go out at once, unless they come inside a held event, because the order must stay. What is left when the stream ends without an empty line is treated as an event and passed on; when the engine cuts the stream off, it is passed on as it came.
- **An answer that is not streamed** is held until it is complete, except the spaces that oMLX sends early. Only then is it known to be JSON, and its length. Passing it on in pieces would need no memory, but could have changed the name in something that then turns out not to be JSON. Berth keeps the bytes once, and builds no objects from them. Scanning 44 MB of embeddings took 0.2 s on Windows, during which Berth does nothing else. Its status goes out with the first byte that does, so without early spaces it waits for the whole answer too.
- **Output of a stream** is still found in what the engine sent, not in what Berth passes on, so the place of a dropped request is freed as before.
- **`Berth-Alias` is the alias the load was given**, because a workload can point to another one by the time the answer comes. Aliases have only letters, digits and `._:/@-` today. Should that change, everything but visible ASCII, and `%`, is percent-encoded as UTF-8, so that an alias can neither break an answer nor add a header.

### The limit on open files

Built on 2026-12-25 (issue 116): `src/berth/open_files.py`. Each request that Berth forwards takes two connections, the client's and the one to the engine, and each counts as an open file. launchd on macOS lets a service have 256, which is about 120 requests with those that wait, and systemd 1024.

| Question | Choice | Why |
|---|---|---|
| Who raises it | `berth serve` itself, at its start: its soft limit to 10,240, or to the hard limit where that is lower. A higher one stays. The log says the limit in force. Not chosen: `SoftResourceLimits` in the example service. Each host would have to copy it, and a Berth started by hand would still have 256 | A program may do that without any right, and the hard limit is none on macOS and 1,048,576 under systemd on Ubuntu 24.04 |
| Why not to the hard limit | 10,240 is about 5,000 requests, far more than a host serves | By its manual macOS refuses a higher number although its hard limit is none |
| Its engines | Get the limit that Berth was started with, as before | Nothing is known to need more, and a program can behave differently with another limit |
| How they get it | Berth starts its own Python, which sets the limit back and then becomes the engine in the same process. It took 11 ms on Linux. Not chosen: `preexec_fn`, which by Python's documentation can hang in a program with threads, and Berth as a whole would hang with it. Nor a shell: macOS takes the `DYLD_` variables away from its own | A process inherits the limit, and Python has no other option for it |

A program that is not there is still found before the start, with the same reason and log line. One that is there and cannot be run ends with an exit code instead, and the log says why.

Tried on Linux with a limit of 256: 120 requests at once, and an engine of `berth serve` that still had 256. As a service of systemd 255, 1024 became 10,240. Not tried on macOS yet.

## How Berth answers

Built on 2026-12-22 (issue 6). `src/berth/front_door.py` has the endpoints and errors, `src/berth/keys.py` the keys, and `src/berth/serve.py` starting and stopping. Every endpoint, field and status is in [http-api.md](http-api.md). These choices settle what the design had left to build step 1:

| Question | Choice | Why |
|---|---|---|
| Unknown name | `404` | What OpenAI clients expect |
| A model that can never fit, or cannot be served for another reason | `503` with the reason and no `Retry-After`. It is listed under `rejected` in state, and in `/v1/models` with `ready: false` | Trying again does not help until the configuration changes. A name that vanished from the list would look like a typing error |
| The catalog refuses | The same `503`, with the catalog's reason, as far as it may be shown ("The catalog's words") | The same meaning for the client |
| The engine fails to start, or dies while loaded | `502` for the requests that wait. The load is forgotten and the next request tries again | No restart loop |
| `Retry-After` | 10 s after the hold limit and while Berth stops. The catalog's number while it makes the files ready | |
| `/v1/models` | The OpenAI list plus one object, `berth`, for each name | A client that does not know the object ignores it |
| The context length in `/v1/models` | `max_model_len` beside `id`, for every name. `null` where Berth has none to give, so also for oMLX. Not chosen: asking oMLX for the length it lists | oMLX gives its own in a field of that name, so a client may know it already. The list calls no engine |
| What clients find chat models with | `context_length` and `architecture.output_modalities`, as in OpenRouter's model list, beside `max_model_len`. A name that cannot be served has an empty list of outputs. Not chosen: `supported_parameters`, also not as an empty list | OpenCode reads neither `max_model_len` nor `berth`. Berth does not know whether a model calls tools: without the field OpenCode leaves tools on, and an empty list would turn them off (read in its source, 2.6.7) |
| The words in `output_modalities` | Those that OpenRouter's own list uses for models of one kind: `text`, `image`, `video`, `embeddings` and `rerank` (seen in its list of 803 models on 2026-12-31). A model for speech is `speech` there, and one that writes down speech `transcription`; `audio` is only for chat models that also answer with sound. Berth's tasks `speech` and `transcription` have those words | A client that knows the one list understands the other |
| All names in one list | Every kind is listed. OpenRouter leaves out what does not answer with text unless the request has `output_modalities` in its query, which Berth ignores | Clients of Berth, the converter for videos among them, find their models in the whole list |
| Operator endpoints | Under `/api/v1/`, apart from the clients' `/v1/`. An unload names a load by its `id`, not a model | The management API (step 2) goes there too. One name can have two loads at once |
| Which key opens what | An inference key opens the clients' endpoints and the admin key the operator's, never both. A key that is both opens only the clients' | A key given in the wrong place must not give operator access |
| The file with the admin key | Read again at most once a second, when a request comes. A file that cannot be read leaves the last keys valid, an empty one lets nobody in | No restart to change a key. Replacing the file must not lock the operator out for a moment |
| Keys in memory | Only a SHA-256 digest of each. Every digest is compared, in constant time | |
| Whose request it is (issue 86) | The operator writes a name behind the key: `<key> client=<name>`. Berth looks it up once, when it checks the key, and keeps it with the request. Without a name it is `unnamed` | Clients reach Berth through the LLM gateway or directly, so only Berth sees all use. **Not chosen**: the address, `User-Agent` or the `user` field, which are the client's own claims |
| Why the word `client=` | A line with anything else behind the key is a mistake, and so is one that begins with `client=` | With only `<name> <key>`, somebody who swaps the two makes the name a key that opens Berth, and has the real key logged as a name. The same goes for a name whose key was forgotten |
| Names and older versions | An older Berth does not start with a file that holds a name, and says which line is not a key. Accepted by the owner on 2026-12-23 | The cause is easy to see, and taking the names out solves it. **Not chosen**: a name in a comment line, which older versions skip. A comment that changes what Berth does is easy to break without noticing |
| Ready, and requests running | Ready is the engine's health endpoint; requests are counted by Berth. The engine is asked only after a dropped request | See "A dropped request" under "Decisions" |
| When a streamed answer has begun | With its first output. The status, pings, progress events (`return_progress`) and the opening events of `/v1/responses` do not count | `llama-server` sends all of these before it has read the prompt, and may still be busy with it when a client leaves then. oMLX's empty chunks and its first chat chunk, which has only the role, do not count either |
| When the last output came (issue 125) | Every piece of a streamed answer is judged by the rule in the row above, to the end of the stream. It costs about 3 µs for each token, where putting in the client's model name costs about 37 µs (measured on Windows) | A model that hangs often still sends pings, so the time of the last byte would hide it. **Not chosen**: reading `stream` in the request to tell an answer that is not streamed from one that has not begun. Berth reads only the model's name, and one sentence can say both |
| Output of an answer for images | None is counted, streamed or not | What comes before the picture is progress |
| Output of a transcription | Counted as for chat | It is text, and oMLX can stream it |
| A request stopped by hand (issue 126) | `400` with the code `request_stopped` when nothing was sent. The connection is cut when something was, also when it was only the status or spaces | OpenAI's client libraries repeat `408`, `409`, `429` and every `5xx` by themselves, which would undo the stop. Of the others, `400` is one that the LLM gateway was seen to pass on with code and message. **Not chosen**: `404`, which reads like an unknown model; `401` and `403`, which read like a wrong key, and `401` makes the gateway leave the key out; `499`, which is no standard status. `400` blames the request, so the message says that nothing is wrong with it. After a part of an answer, an error in the stream could be taken for its end |
| Stopping | Requests that wait get `503`, running answers get 30 s, then the engine instances are stopped. A second signal skips the 30 s | An answer in progress is not cut off by a restart |

**What is never logged or answered**: request and response bodies, keys, engine commands, addresses and folders. aiohttp's own errors for a request it cannot parse quote the request, a key included, so only their type is logged. For an error in Berth itself, the log has the type and the place in the code, not the message. A model name that Berth does not know is not logged either: a client can put anything there. The name of a client is logged, because the operator gave it, and no client is told it. What the catalog says goes through a filter: "The catalog's words". All of this holds for `log_level: debug` too.

**What is logged** is in [configuration.md](configuration.md), "The log". Choices made on 2026-12-23, when the owner asked for enough to troubleshoot with and no prompts:

| Question | Choice | Why |
|---|---|---|
| Failed requests | One warning each, with an id, the model, the status, the time and Berth's own reason | Before, most reached only the client: a load that failed on oMLX, an engine's `500`, an expired hold, a wrong key |
| What an engine says in an error | Its status only | The text can quote the request |
| Debug level | For Berth's own lines only, aiohttp and asyncio stay at `info` | Berth cannot vouch for what a library says at debug level |
| Where it is set | `log_level`, one of the settings that Berth keeps, and no option on the command line | One place is enough, and it changes without a restart |
| Failures the scheduler decides | It hands them out as actions, which `load_runner.py` logs | `loads.py` stays pure |

For about 0.1 s after an engine instance has died, until Berth notices, a request can still be forwarded to it and gets `502`.

### Usage totals

Built on 2026-12-27 (issue 87): hourly totals of requests and tokens, by client, model and engine. What counts as what, every field and the endpoint are in [http-api.md](http-api.md), "Usage totals". `src/berth/answer_facts.py` holds what an answer says about itself, `src/berth/usage.py` the totals, and `src/berth/usage_file.py` the file.

**Who counts what**: whoever does the work measures it. Berth has requests, failures, tokens and times, the catalog has space, copies and transfers. Its count of requests for each model stays as small as it is, and learns no workload and no client.

**What Berth reads of an answer**: the scan that finds `model` also finds `usage`, `timings`, `error` and `type` at the top of an answer or event, and `usage` and `error` directly inside its `response`. Of these it keeps the token counts, whether there was an error, and whether a stream has said its last word. Text that only looks like one of them is inside a JSON string, so it is never taken for one. Nothing waits for this, and what the client gets is as before.

**What it costs**: 0.4 µs more for each token of an ordinary chat stream, and 2 to 4 µs when an engine sends `usage` or `timings` with every event. Putting in the model's name took 14 µs in the same run (measured on Windows on 2026-12-27, the best of 300 rounds).

| Question | Choice | Why |
|---|---|---|
| Hours or requests | On disk, one row for each hour and combination of client, name, model, engine and task | A row for each request would answer any question later, but also shows when somebody used what (owner, 2026-12-23). Single requests are kept in memory only: "Recent requests" |
| Where they are kept | `usage.sqlite3` in `data_dir`, with Python's own `sqlite3` | For workloads SQLite was not chosen, because a person should be able to read and edit that file. Nobody edits totals. There are many rows, each is raised again and again, and a question adds up a part of them. **Not chosen**: Prometheus alone, which is not made for exact totals ([research](research/2026-12-24-metrics-standards.md)) |
| When they are written | Every 10 s, before an answer of the API, and when Berth stops. A thread of its own does it, one use after the other | A request adds a few numbers in memory, and never waits for the disk or fails because of it. A crash loses the last seconds |
| An open file | It is opened for each use and closed after it, with SQLite's ordinary journal | It costs milliseconds, and a file that was put back or moved away is noticed. **Not chosen**: the write-ahead log. It keeps a part of the totals in a second file, which a copy would miss |
| The file cannot be written | The totals stay in memory and are tried again, up to 10,000 rows | A full disk must not stop inference |
| The file is damaged | It gets another name, and Berth begins a new one. So does a file that is a database of something else | Berth cannot repair it, and somebody else perhaps can |
| The last write | When the last request has ended, while the engines are stopped. It has 3 s, then Berth ends without it | A disk that hangs must not hold up a stop, or the service manager kills Berth |
| Where a request is counted | At one place, when its handler ends: `FrontDoor._count` | So each counts once. The counters of issue 88 belong there too |
| Client gone, or Berth stopping | Berth cuts off the last answers itself, notes which, and waits until they have ended | aiohttp cancels a handler in the same way for both, and does not wait for it, so the last requests would be counted wrongly or not at all |
| A request stopped by hand | `failed` | An engine had it, its client was still there, and no whole answer came back. `refused` is for requests that no engine got |
| A client that leaves after the last event of a stream | `answered` | It has the whole answer. Some client libraries close the connection at `[DONE]`, a moment before the engine has ended its answer |
| An error first, and then the client leaves | `failed` | The error came first, and is probably why |
| A measurement | Not counted | It is Berth's own request, and comes to no endpoint for inference |
| Tokens of a transcription | Never taken, and not in `tokens_unknown`. The request, its times and how it ended count as any other | By their source `mlx-serve` gives none, and oMLX only in a stream, with an input of 0 for Qwen3-ASR. Sums of these would mean nothing |
| A request refused because the host is reserved | `refused` | Berth gave the error, and no engine got it |
| Counts that are not complete | Not known, when the input or the output is missing | Half of them would make the sums wrong without a sign of it. Only a missing count of cached tokens is taken as none |
| What the measurement reads ("Why Berth measures how fast a model answers") | It keeps a reader of its own | It needs the text of each event, builds objects from every line, and treats a count of 0 as not known. For all answers of all clients that costs too much, and 0 is a count here |

### Recent requests

Built on 2026-12-31 (issue 177): the last 1,000 requests, each with its token counts, times and outcome, and the generation rate of each load. `src/berth/history.py` keeps them, and the endpoint and fields are in [http-api.md](http-api.md). The hourly totals stay as they are.

| Question | Choice | Why |
|---|---|---|
| Where they are kept | In memory, the last 1,000, gone when Berth ends (owner, 2026-12-31) | It shows what one request took, without a lasting record of who used what. It needs no new file layout, no time limit and no step before going back to an older Berth. **Not chosen**: a row for each request on disk |
| Which requests | Those the usage totals count, refused and failed ones too | They are counted at the same place, so the two agree. `usage_keep_days: 0` turns off only the totals |
| The rate | Output tokens less one, over the time from the first output to the end. For chat requests answered in a stream, with counts | It is the inverse of the time per output token of the metrics (issue 88). The time without streaming is not known. **Not chosen**: an average over requests |
| The rate of a load | That of its last request that has one. Kept beside the scheduler, by the load's id | The scheduler stays as it is: nothing it decides depends on a rate |

**Seen on 2026-12-31** on Linux, CPU only, with conda-forge's `llama-server` 1.2.0-dev (package 13842) and two small models with random weights, one for chat and one for embeddings. The counts were those that the client got, streamed with and without `stream_options.include_usage`, not streamed, and for embeddings. The rate was within 0.1 % of the client's own clock. When a client left in the middle of a stream, the counts were not known, because this engine sends them with the last event. They were known when the request had `timings_per_token`.

## How loads are scheduled

Built on 2026-12-22 (issue 4). `src/berth/loads.py` makes every decision and is pure: it is told what happened and the time, and answers what to start, stop, forward and refuse. `src/berth/load_runner.py` carries that out in tasks of its own. The rules are in the table under "Decisions"; these are the choices made where the table left room:

- **Which load it is** depends on aliases, never on paths or revisions. That is what lets a load go on answering after its alias has moved.
- **Order**: by arrival, across all models. See "One order for memory".
- **Nothing is unloaded in vain**: idle loads are evicted only when that makes enough room, and one whose room is not needed is left. When draining is needed too, the idle ones are kept until the drain is done. A drain is taken back when nobody waits for the room any more.
- **A model that becomes resident while it is drained for another load** stays: that drain ends with the edit, and the requests that queued for it are forwarded at once. The other load has another busy model drained if that makes enough room. If it can never fit beside the resident model, its requests are refused. An unload or reload by hand goes on, because the user asked for it, and can still be cancelled.
- **Which busy load to drain**: the least recently used one that is enough alone, else several.
- **Memory is counted** from the start of an engine instance until its process is gone, and what its requests take with it ("Counting what a load uses"). A load that replaces another of the same names starts only after that. If stopping fails, it is tried again and the memory stays counted.
- **A changed `memory_gb`** counts at once for a load in memory. A new estimate does not, when it comes from other files than the load was given.
- **A load by hand** (issue 103) is kept by the name it was asked for, apart from the resident mark and a reload. Several names share one load, and what was asked for one of them ends when that name is deleted, or leads to another load because of an edit, while the others go on. Cancel takes back what was asked for all of them, because the user cancels the load they see. It is kept until the model is in memory, so that a start which has to be repeated with the engine empty is not lost when no request waits any more. A model that is in memory is left alone, even while it is drained: the user or a waiting load asked for that.
- **How long each part of a load took** is counted here, from the same clock as every other time. A start that is repeated with the engine empty is forgotten and not added up, so that `loading_s` is how long the model takes to load.
- **When an idle load is unloaded** (issue 124) is one rule, `_idle_until` in `loads.py`. Unloading, the timer and state all use it, so what state says is what happens, unless the load goes earlier for another one. State gives the seconds that are left and not a time of day: a browser with another clock then shows the right thing.
- **When a load failed** (issue 124) is a time of day, like that of the last request, because a failure can be a week old. The scheduler has no clock, so `decide` is given the time of day, and notes it for each failure that has none yet. `decide` follows every event at once, so this one place covers all the ways to fail. Not chosen: giving the time to each event that can fail, where one could be forgotten; and counting back from Berth's own clock, which can stand still while the host sleeps.
- **The running requests of a load** (issue 125) are in state with their id, name, endpoint and times. The scheduler keeps what it is told, and works out the ages when state is read. Forwarding says when output has come, through the request's place, and the runner adds the time, so `loads.py` still reads no clock. The list is made from the same requests that `in_flight` counts, so the two always agree. A request in the queue is not in it: nothing works on it, and its number says enough.
- **A request whose client has left** is marked in both cases in which it keeps its place: while the engine is asked about it, and while Berth waits for the engine's answer (embeddings on `mlx-serve`). One for images is not seen this way, because its place is free at once.
- **A request stopped by hand** (issue 126) goes the way of one whose client leaves: aiohttp cancels its handler then, and so does the stop. So there is one set of rules for the place and the engine, and one path that is tested. `loads.py` only says whether it can be stopped and marks it. When the client leaves in the same moment, or while the request is being ended, the client has left: Berth writes no error to somebody who is gone. A task counts how often it was cancelled, which tells the two apart, as in `asyncio.timeout`. A stop that comes once the answer has ended finds no request.
- **It can be stopped once**, and not when its client has left. All that Berth can do has been done then, and a second cancel would interrupt that. The API answers `409` and not `404`, because state still lists the request.
- **Unload and reload** are refused while the model is waiting or loading. A reload loads the model again also when no request waits.
- **A dropped request**: the engine gives a number, not which requests. Berth asks every second, and counts only requests forwarded at least a second earlier as having arrived. A dropped request is over when the number is too low for every dropped one to be running. An answer Berth is still passing on is no proof that the engine still works on it, because its client may read slowly. Until then the dropped request counts as in flight, and queued requests are forwarded only when the number shows that the engine has a place free. When the engine does not answer, the place stays taken. Embeddings on `mlx-serve` are the exception: "What `mlx-serve` does". Until a streamed answer has begun, a request counts as not streamed.

**One order for memory** (issue 230, from rules 5 and 6 of issue 206). A request can wait for memory in two ways: its model is not loaded, or it is, and the context of the request does not fit. Both stand in one line.

| Question | Choice | Why |
|---|---|---|
| The order | By arrival. A load has the place of the oldest request that waits for it, or of the command to load it. A resident load goes before all others | The others were only promised what the resident ones leave |
| What came later | Gets only memory that what came before does not need, now and once the models that make way for that are gone. So requests that fit together run together | Else small models could keep a large one out for good |
| A later request that needs no more memory | Goes on, as long as its model is not drained | It takes nothing from anybody |
| A model that is drained | Still gets the requests that came before the one that it makes way for | They were first |
| A model that was just loaded | Gets one request before it makes way, also when an earlier one could not have the memory until then. **Changed**: it was all that were queued when it became ready | No load is for nothing. Answering them all would put later ones first |
| Several busy models that have to go | One that is done first stays drained until the others are | It would be given later requests meanwhile, and a model that needs two busy ones gone would never get its turn |
| The context of the first request of a load | What comes later leaves room for it. The load itself does not wait for it | Else a later load could take that memory, and the request would wait for it after the load |
| Who keeps no place | A load whose files the catalog still prepares, one whose engine is in trouble, one that has no room beside what resident models really take, and one that the host has too little free memory for | It can last, and the others would wait for nothing. A load by hand has no time limit, so it could be for good |
| A request that seems to need more than there is | It waits until it has the budget to itself, runs and is measured. It is not let in beside an earlier one with less | The memory per token can be many times too high, so nothing is refused for it (owner, 2027-01-01) |
| A model that can never fit | Refused at once with the reason, as before | Waiting is of no use |
| A prompt that is longer than the context length | **Not refused by Berth.** The engine does that | Berth knows only the bytes of a request. A picture has many for few tokens, and Berth does not read whether there is one. An estimate would refuse requests that the engine answers |
| `drain_after_s` | Left for free memory that is low, and for a model that comes back by itself | The reasons for that wait are not those of a request: a low number may pass |
| What is said | State names the models that a request waits for. The error to a client does not | The model list may hide them |

**With real engines** (macOS, 2027-01-01, a budget of 88 GB): a model of 35 GB on `llama-server` and one of 63 GB on `mlx-serve`, which do not fit together. While the first wrote 2,500 tokens, four requests came within 2 s: for the second, twice for the first, and for the second again. All were answered in full and in that order, after 44, 54, 54 and 66 s. The first took about 4 s to load and the second about 7, each after 2 to 3 s for the unload. A prompt of 52,243 tokens for the first waited for a running answer of the second, and a later request for the second came after it.

On a multi-model engine (issue 10), which holds a model once:

- **A load of a model that is in memory with other load settings** has that one unloaded first, whatever room there is, and starts when it is gone. An idle one goes at once, a busy one is drained, and one that is resident or loading is waited for. When it also needs more room, nothing is unloaded before all of it can be had.
- **Names that differ only in request settings** share a load while the engine can give each request its own, and take turns while it cannot. When that changes, the names and the requests that wait are put into other groups. A request whose settings the engine is still being asked to take keeps the model in memory, also from a release by the catalog, and keeps its place: later ones pass only while that leaves one free for it ("Request settings on oMLX").
- **Two aliases of the same files** are one model to the engine, also when one path goes through a link or differs in upper and lower case on a file system that ignores that, so they take turns too.
- **While the engine is away**, its loads keep their memory counted, and neither idle time nor an unload by hand has an effect before it is back. State and `/v1/models` report as `unknown` those that were loaded, because nobody can say whether the model is still in memory. One that is loading or unloading keeps that phase: it says what Berth is doing, not that the model can answer. `unknown` is only reported. The scheduler has no such phase, so its rules and what the catalog is told ("The catalog source") do not depend on it.

### Models that are kept loaded when possible

Built on 2027-01-01 (issue 193), and tested with fake engines only. `_use_free_room` in `loads.py` has the rules for coming back. It runs in each `decide` after room was made for everything that something has asked for.

| Question | Choice | Why |
|---|---|---|
| When it comes back | Once there has been room for it for `drain_after_s` without a break. At once at the start and when the mark is set | Requests that come one after the other leave gaps. Nothing is ever unloaded for the return, so two models cannot take turns by themselves, whatever the wait is. One that went because free memory was low comes back only when there is room for what it really had, as far as that was measured, and not just for its size. Otherwise a model that takes more than its size would come and go for ever |
| What room is | The budget, with a pool or maximum, and with `keep_free_gb` the host's free memory, both for the whole time. Less the size of every load that something has asked for and that is not in memory yet | On macOS the free memory can be too low for a while ("File pages on macOS"). That only delays a return. When free memory stays low, such a model goes after all others that are idle (issue 192) |
| How often free memory is measured for it | Every 10 s, and only while there is room in the budget. Again just before the start, if that is older than 2 s | It can wait for days |
| Before there is room | It has no load, and the catalog is not asked for its files. State lists it in `not_loaded`, with the reason | A load that waits for room counts as a use of its files: the catalog could then not replace or remove them, for as long as the wait goes on |
| When its room goes while the catalog prepares its files | The load is dropped, and it waits anew | The files are still copied, so the next try is short |
| After an unload by hand | It stays away until the next request or a restart. During a reservation, until that is over, as a resident model | The user asked for it. A program that reserves the host unloads everything first |
| After a failure, when its engine instance ended, or the catalog refused | Until the next request, as a resident model | It would fail again and again |
| After a release by the catalog | It waits as for room, then asks the catalog to prepare, and loads after `ready` | The catalog answers `ready` only once it is done with the files |
| oMLX unloaded it by itself | Until the next request. If oMLX was away, it comes back | Otherwise both could go on for ever |
| Same model with other load settings on a multi-model engine | The one in memory stays. The other waits, and a request for it replaces the first | The engine holds a model once |
| A model that oMLX can find only while it is empty | Waits until its others are gone. They are not unloaded for it | As for any other room |
| Another load needs a newer revision of its files | It is unloaded for that when idle, like one without the mark | Otherwise it would hold up the update for ever, because it never gets idle for long enough |
| The order among several | Of those in memory the least recently used goes first. To come back, in the order of the names | |

### The last events

Built on 2026-12-25 (issue 127). State has the last 50 things that the scheduler did or was told, and the State page lists them at its end, so that "why is my model gone?" has an answer without the log on the host. `src/berth/events.py` keeps the list and is pure like `loads.py`, which fills it. The fields are in [http-api.md](http-api.md), "With the admin key".

**It is no log**, and the UI still shows none. The list has whole sentences about loads and engines for the operator, and nothing about single requests. It is short, in memory only, and gone when Berth ends. The same event again takes no new line, so it does not say each time that something happened. The log has each time, the requests and what an engine printed, for somebody on the host.

| Question | Choice | Why |
|---|---|---|
| Where the events are made | In the scheduler, not from the log and not beside `load_runner.py` | Only the scheduler knows which load needs whose room, and every cause passes through it. Read from the log, the list would depend on its level and its wording. The scheduler gets the time of day passed in, so it stays pure |
| What is an event | A load begins, is loaded, is unloaded, fails, is refused by the catalog or waits for memory; a multi-model engine cannot be used, or can again; it becomes so short of memory that it can abort requests (`hard`) | Requests are none: they would push out everything else. The catalog going away is none either: the page has a notice for it, and loads go on without it. Nor is a reservation of the host: it has a notice too, and the log says when one began and how it ended |
| Names in a sentence | A load's workloads, at most three and then how many more. Its alias when it has none | A user knows the name that a client asks for |
| An unload | Says for which load the room is needed, also after a drain. On a multi-model engine, where the same model may have to go for other load settings, another alias or an empty engine, it says that | There the room is often not the reason |
| An engine instance that ends by itself | One event, with the reason, and not a failure and an unload | One thing has happened |
| A load that waits | At most one event for the host's free memory and one for the budget, and none when idle models are evicted for it at once | What it waits for can change many times a minute. State has it as it is now |
| An engine that has not answered since Berth started | No event before the first real answer or failure | It has not gone away |
| A multi-model engine that is short of memory (issue 191) | Only a change to `hard` is an event (owner). Not one to `soft`, also from `hard`, nor a return to `ok`, nor the level that the engine has at its first answer. The sentence has no numbers | `soft` may come and go often, and State shows it while it lasts. A `hard` that comes and goes counts up on one line |
| What counts as the same event | The same sentence about the same load, by names, alias and engine. How long loading took, the sizes of a wait for free memory and numbers in the catalog's words may differ, and the line has the last ones | An exit code that changes is news, a size is not |
| The same event again | Counts up and moves to the front, whatever was in between. The line has the time of the last and of the first | A load that fails at each request alternates between "is loading" and "could not be loaded", so looking at the newest line alone would not help |

**What may be in it** follows the rules for the log ("How Berth answers"). The reasons from engines are Berth's own sentences, and none of them quotes an engine. Only the catalog's reason for a refusal is in somebody else's words. It has been through the filter before it gets to the scheduler, so an event has the same words as `failed`, the log and the client ("The catalog's words").

### Why Berth measures how fast a model answers

Built on 2026-12-25 (issue 131), in `src/berth/speed.py`. Which engine, draft or context length to choose for a model is a question that only this host can answer, and Berth is where they are chosen. A benchmark tool answers it too, but each asks in its own way, needs a key and a command line, and does not know whether the model was loaded or what else went on. Berth knows both. The command and every field are in [http-api.md](http-api.md), "Measuring how fast a name answers".

| Question | Choice | Why |
|---|---|---|
| What it is | One request of Berth's own that goes through the scheduler like a client's | It then has the queue, the place and the eviction rules that are tested already, and shows what a client would get. **Not chosen**: a request past the scheduler. It could start an engine nobody counts, or take a place that is a client's |
| What makes it different from a client's | It has no hold limit, it does not count as a request, and it does not change when the model was last asked for | The user has asked for it, as for a load by hand, and a large model can take longer than the hold. The catalog keeps files that are used, and trying a model out is no use |
| Where the times come from | Berth's own clock, at the place where a client's answer passes through too | It is the same for all engines, and a client can check it. **Not chosen**: the `timings` of `llama-server` and what others report in their own form. They leave out what lies between the engine and the client, and each means something else by them |
| Where the number of tokens comes from | The `usage` that a client can ask for in a stream (`stream_options.include_usage`). Without it the speed is not known | An event is not a token: with a draft, several come in one. Berth has no tokenizer, and does not guess |
| The prompt | One fixed text, with a number that is new each time in front. The model has to retell it as prose | A cache compares a prompt from its beginning, so this makes it useless, also the one on disk. Prose, because a draft model guesses a list or a count almost without mistakes and would look better than it is in use. **Not chosen**: a prompt of the user's own. Results could not be compared, and Berth would hold the text of a request |
| Its length | About 1,000 tokens, and at most 256 for the answer | Enough to see how fast a prompt is read, and short enough that a slow model is done in a minute or two. It has to fit in a context length of 2,048 tokens, and a name with less is refused |
| An engine that hangs | The measurement ends without a result when the engine has sent no output for 10 minutes, counted from sending the prompt and again from each output. Pings and progress are no output, as everywhere. The wait before that, for the load, for room or in the queue, has no limit | A client gives up at some time, and a measurement has none. It would run until somebody cancels it, and until then no other name could be measured. The time is long, because a slow model may read the prompt for minutes, and slow but steady output never ends it. It is fixed: a setting would be one more thing to explain, for a case that should not happen |
| Its place in the load after that | The same as for a client that leaves ("A dropped request" under "Decisions"). After any output the place is free at once. Without any, it stays taken until the engine says that it has stopped working on the request. **So an engine that never says so, or does not answer Berth either, still keeps the place**: the model cannot be evicted, an unload waits, and a new measurement of a name of this load may wait in its queue until it is cancelled. Other names can be measured. Only the end of the engine instance frees the place then | It is so for every request, and no reason for a rule of its own: a place that is freed while the engine works on makes the next request wait where Berth cannot see it |
| One at a time | A second command is refused, and does not wait | Two would slow each other down, and a list of commands that wait would need a page of its own |
| Other requests | They go on, and the result says that there were some | Holding them back would make the host unusable for as long as it takes. Berth knows of its own loads only: another program that is busy is not seen |
| The memory | Read before the prompt is sent, then every 2 s, and at the end | Berth looks through all processes of the host for it. While that ran beside the request, the first token was noticed up to 80 ms late on Windows |
| Where the results are | In memory, the last one for each name | They are for comparing now. A history belongs to a system for metrics ([research](research/2026-12-24-metrics-standards.md)) |

**What the values do not claim**:

- **Not how fast a model is, but how fast one answer was.** The model chooses its words by chance, and with a draft the speed depends on them. The host may be warm, or busy with something Berth does not see.
- **Not the speed with a long prompt or with several requests at once.** Reading 1,000 tokens says little about reading 50,000.
- **Not how good the answer is.** Nobody looks at it.
- **The speed of the prompt is a little too low**, because the first token of the answer is in its time too. The shorter the time, the more that counts.
- **The first answer after a load can be slower** than the next ones, when an engine reads the model file only as it needs it.
- **The memory of a model in oMLX** is from when it was loaded ("Measured memory"), and is not known for an answer that ends within 2 s after that.

**How exact they are**: the page says that a client on the same host sees the same speed of the answer to within 5 %, and the same time to the first token to within 50 ms or 5 %, whichever is more. The speed of the prompt is worked out from that time, so the page promises nothing closer for it. That was tried on Windows on 2026-12-25 with fake engines of all three types that keep to a set speed, each request once measured and once sent by a client: the speeds differed by up to 3 %, and the time to the first token by up to 35 ms. `tests/test_speed.py` repeats it. **With real engines**, on macOS on 2026-12-27 with a small model on each of the three, measured in turns with a client, five times each and with the same pause before both: the speed of the answer differed by up to 0.9 %, the time to the first token by up to 8 ms, and the speed of the prompt by up to 9 %, because that time was about 70 ms. After a pause of a second the first token came 16 to 22 ms later than right after another request, for a client too.

### Reserving the host

Built on 2026-12-25 for ModelKnots, a program that times models, and needs to be alone on the host for that. `src/berth/reservation.py` has the reservation and its id, `loads.py` what it changes. The endpoints are in [http-api.md](http-api.md), "Reserving the host". **Decided while building, and open to change**: the owner has seen none of these choices yet.

| Question | Choice | Why |
|---|---|---|
| What others get meanwhile | `503` at once, with a `code` of its own and `Retry-After` | The LLM gateway asks its fallback at once ("What the LLM gateway does with Berth's answers"). Not chosen: holding them. A test takes much longer than any hold, and the requests that waited would all arrive in the middle of what is timed |
| Requests that run or are held already | Go on, with the loads they wait for | An answer in progress is never cut off, and a held one was accepted. The program that reserves can see them in state and wait |
| How long | 600 s at most, and the program renews it. Kept in memory only | A program that dies leaves nothing behind for longer than what it last asked for. A restart of Berth ends it too, and the renewal says so |
| Who may reserve | Whoever has the admin key | It keeps every other client out |
| What names it | A random id, in a header of the request. It is answered once, and never logged or shown | An inference key can be shared by several clients, so it cannot tell them apart. A header leaves the body as it is |
| Who ends it | The program with its id, and the user without it, also in the UI | The user must not have to wait for a program, or look for its id |
| A measurement (issue 131) | Refused like a request without the id. One that was asked for before goes on, also while it still waits | For the scheduler it is a request ("Why Berth measures how fast a model answers"), and it would be at work beside what the program times. Not chosen: letting the program start one with its id. It sends requests of its own |
| What Berth loads meanwhile | Nothing by itself: no resident model, and no reload. What a request with the id or a load by hand asks for is loaded | A load that nobody expects would take memory and time from the test |
| A resident model that is unloaded meanwhile | Loaded again afterwards, whoever unloaded it. This holds for the end by any way, also the program's death | Such a program unloads all models first. Before, a resident model stayed away until the next request asked for it. Not chosen: telling apart who asked for the unload, by the header. The user can take the resident mark away |
| An unload that still waits when it ends | Taken back for a model that is kept loaded, always or when possible, and carried out for any other | It would be loaded again as soon as it was gone |
| Other models that were unloaded | Not loaded again | The next request does that, as after any unload |
| `/v1/models` | Unchanged, and `ready` stays `true` | A model that vanished or became unready there would be taken out of a client's list, though the reservation is over soon |
| The hooks | Unchanged | What the catalog needs to know is which files are in use |
| An id that is not the current one | Counts as none. When there is no reservation, the request is taken like any other | A program learns from its next renewal that it has lost the reservation. Not chosen: refusing it, which would make the header mean something outside a reservation |

What it does not give: clients that call an engine without Berth, such as an oMLX at its own address, are not kept out ("Engines that manage themselves").

## The catalog source

Built on 2026-12-22 (issues 7 and 8). `src/berth/catalog.py` asks the catalog, `src/berth/hooks.py` answers it, `src/berth/inventory.py` reads its inventory and keeps the last one on disk, and `resolve.py`, `loads.py` and `entries.py` have the rules. What goes over the wire is in the [hook contract](hook-contract.md), the settings in [configuration.md](configuration.md), "The catalog source".

| Question | Choice | Why |
|---|---|---|
| When Berth asks for files | For every load, when the load begins and before it waits for room. Until the answer it has the phase `preparing`, takes no memory, and nothing is evicted or drained for it, with one exception in the next row | A copy can take an hour, or be refused. A model that answers must not go for that |
| A load that waits for an update which an older load holds up (issue 139) | Berth unloads the loads with another revision of one of its files, once the catalog says that it waits for nothing else (`waits_for_unload`) and they are idle. Never a resident one, and a busy one is not drained: it goes when it is idle, if the other load still waits then. Decided by the owner on 2026-12-27. Not chosen: leaving it, so that the operator has to unload the first by hand; draining a busy one, as is done for room; and unloading at every `preparing`, which would take a model that answers away for a copy that runs for an hour without it | Two workloads for one model with other load settings are two loads. The catalog replaces no file that is loaded, so the second one waited until the first had been idle for its idle unload time, or for ever when that one was asked often enough |
| A model whose newer revision has no verified copy yet (issue 139) | The catalog keeps it in the inventory, and Berth asks prepare for it. Decided by the owner on 2026-12-27. Not chosen: Berth asking prepare for an alias that was in an earlier inventory, which guesses at what the catalog means by leaving it out; and leaving it | A request during an update was refused at once, as for a model that does not exist |
| Who shares one question | All requests for one load, and nobody else. Berth stops asking when nobody waits any more; the catalog goes on | Which files are needed depends on the load settings, through the draft |
| A load that is waiting for room when its alias moves | Prepared again | The path may now lead to files of another size |
| How large a load is | The inventory's bytes of the model, what it always needs and the draft in use, with the engine's overhead as in the row "Memory" under "Decisions". Prepare gives no sizes, so when it names other revisions than the inventory, Berth gets the inventory first | Berth looks at none of the catalog's files |
| How the paths are checked | As text: absolute, on this host, without `..`, and a kind of path the format can have. They go to the engine as an argument of their own, never through a shell | The catalog has verified the file, and a look at it would tell Berth nothing it could do better |
| Files that only some engines take (issue 226) | Berth says in both questions which roles it knows, and `NEEDED_ROLES` in `inventory.py` is the one list of them, with the engine types that can be given each. A per-layer embedding table (`ple`) goes to `llama-server` only. On another engine the name is unavailable, with the reason. Said in the query, because ModelHarbor refuses a body with a field more and ignores a query | `llama-server` ends without the table, so a model that needs one must not be offered as complete to a Berth that does not know it |
| How much a per-layer embedding table counts | All its bytes, as any other file, and `memory_gb` cannot be below the size of all files | The engine can read it from the disk on demand, but the catalog does not say yet which part (ModelHarbor's issue 377, Berth's 227). Until then Berth may reserve far more than the load takes |
| When the catalog does not answer | The load uses the inventory's paths, when it has one for every role and none is in doubt. A file is in doubt once prepare has said something else than the inventory: that it is still making files ready for a load that uses it, or that it is another revision now. That holds for every load that uses the file, also after a restart (`src/berth/doubts.py`, kept in the data folder), until prepare says "ready" with the inventory's revision or the inventory has another one. Berth waits for the catalog meanwhile, until the hold ends | An update replaces files in place, so the path in the inventory could lead to half a file, or to another revision whose size and name Berth would report wrongly |
| Which inventory is used | The latest that can be used whole. One with which the resident models do not fit together is not used and not kept, and the reason is shown; an edit that solves it takes it into use | Berth could not start again with it |
| When a loaded model leaves the inventory, or its next revision could not be served | It goes on answering, with the reason shown. The name is withdrawn when the load is gone | A request for a loaded model does not depend on the catalog |
| The only draft | Written into an entry when that is saved, as with registered models. Which drafts count is in the [hook contract](hook-contract.md), "Which draft". When the draft is no longer listed later, the entry is unavailable and stays as it is, even when another one is listed | A draft the user did not choose must not come in without a word, and neither must a plain load |
| A refusal | Goes to every request that waits. The next request asks again. For a resident model, Berth asks again when the inventory says something new about it | A refusal can pass, but asking on a timer would not make it pass |
| Reload by hand | The old load goes first, then the catalog is asked | An update that needs the old files gone could never finish otherwise. If the catalog then refuses, the model is not loaded |
| A model that prepare has just put on disk, for oMLX | Berth unloads what oMLX has, except a resident model, and has it look at its folders again ("Emptying oMLX for a new model") | Decided by the owner on 2026-12-22 |

For the hooks the catalog calls:

| Question | Choice | Why |
|---|---|---|
| How a load is kept from opening a file that the catalog has just found unused | State waits, at most 3 s, for every question to prepare that is open, and shows the load that comes of it. The catalog has to stop saying "ready" before it reads state. Rejected: showing a load that is still being prepared, because an update that waits for the old files would then wait for itself; asking prepare a second time once the load is shown, which is as safe and costs a call for every load | The answer "ready" can be on its way while the catalog reads state. With this, no timing matters: `tests/test_releasing.py` begins a removal at every moment of a load |
| Until when a load is shown | Until its engine instance is gone or its multi-model engine says that the model is | The files are open until then |
| Models of an engine that is away | Shown as loaded, and not released | Protecting too much delays an update. Protecting too little breaks a load |
| Models in oMLX that are not Berth's loads (issue 83) | State asks oMLX for them after the catalog's question has arrived, at the same time as it waits for prepare. The loads and these models are then read in one moment, from the answer to the question that oMLX was asked last, whoever asked it. Not chosen: what Berth saw at its last look, which can be 2 s old, and waiting for prepare first, which would leave oMLX less of the 3 s | The catalog reads state just before it changes a file. A load can fail in Berth after oMLX has answered, while oMLX goes on with it. Berth looks at oMLX before it forgets such a load, so the model is in the loads or in the later answer. A model Berth has just unloaded can be shown for one more reading, which is the safe side |
| Their paths | From the last list of oMLX's models that worked, about once a minute, and state never waits for a new one. Once Berth has asked for a rescan, or has seen oMLX not running, the old paths are not used any more | The list can take long. oMLX names a model after its folder only, so after a new scan the same name can mean another folder. No path protects too much, and a wrong one too little |
| Counting requests (issue 84) | The scheduler has the counts, by alias and revision. A request counts when the front door says that it sends it to the engine now. Not chosen: when the scheduler gives it a place. A client can have left by then, and when several leave together, the place goes from one to the next and each would count. Berth can also still refuse an image edit at that point. Not chosen either: a count on each load | The catalog reads state every 15 s, and a load can come and go in between. By revision, because the statistics of the catalog are about files |
| Requests with the local model source | Not counted | A registered model has no revision, and there is no hook that would tell anyone |
| A release that some of the loads do not allow | Unloads none | The catalog cannot go on with one left, and loading the others again costs time for nothing |
| How long a release waits | 3 s for the unloading and then the disk together. After that the answer says which of the two is not done, and it goes on | The catalog asks again anyway, and a call that waits for a slow engine could time out on its side |
| Paths in the inventory after a release | In doubt until prepare says "ready", wherever the inventory lists the alias, also as a draft that nothing uses | The catalog has just said that it will replace or remove these files, and could go away in the middle |
| When a release is answered `200` | Once its doubt is on disk, for every inventory Berth could still load from, also an older one on disk that could not be replaced. A load does not wait for the disk when prepare tells it something | The catalog changes the files after a `200`. If Berth then crashed before it had written the doubt, it would start with the old paths and no doubt about them |
| A release that cannot be written to disk | Refused, with the reason, though the loads are unloaded by then. The doubt holds while Berth runs. Rejected: `200` with an error in Berth's log, which was so until 2026-12-23, because the catalog would go ahead on a promise that a restart breaks | After a refusal the catalog leaves the files alone and asks again, so nothing is lost but time. The price is that no file of a listed model is updated or removed until Berth's disk can be written, and the catalog shows why |
| A release while the file of doubts could not be read | `200` when its content is broken: everything is in doubt then, also after a restart. Refused when the file could not be opened, because the next start may read it, without this release | The answer is about what a restart would know |
| While Berth stops | The catalog gets no answer from the first moment | Without an answer it changes nothing |
| Where they listen | On an address of their own, with only these two paths, taken before anything is loaded | A mistake in one listener opens nothing on the other |

What this does not cover, all while the catalog does not answer:

- **An update Berth has not heard of.** It hears of one only from a prepare, an inventory or a release. When the catalog begins to replace a file and goes away before any of them, the inventory still looks right, and Berth loads what is there. Only the catalog can close this. ModelHarbor does since 2026-12-23, with a release before the first file changes ([issue 276](https://github.com/cmacnichol/ModelHarbor/issues/276)).
- **A release with no change after it.** When the catalog goes away in between, Berth does not load that alias until it is back, though its files are intact.
- **A refusal** puts nothing in doubt, though its reason can be an update that failed halfway. Most refusals say nothing about the files, and doubting them would stop a good model during an outage.
- **A doubt from prepare that is not on disk**, because Berth crashed before it was written or because it cannot be written, holds while Berth runs and is lost when it restarts. Berth logs an error when it cannot be written. A load does not wait for the disk. A doubt from a release is on disk before the release is answered `200`.
- "Preparing" does not say which file. So a draft that is not ready yet also puts its model in doubt, until the next prepare of either load says "ready".

And while the catalog does answer, **a "ready" for files that are being removed**. Berth's part is done: a "ready" it was given before the catalog reads state shows there as a load, so the catalog can stop before it touches a file. A "ready" given after that reading Berth cannot tell from any other. Only the catalog can withhold it, for every job that removes or replaces a copy, before it reads state. ModelHarbor does since the same change. Release alone does not help, because a request after it asks prepare again.

And at any time, some of what **oMLX does without Berth**. Since 2026-12-24 state names the models there that are not Berth's loads, also one that an earlier Berth left behind and one whose load failed while oMLX went on with it. It does not show:

- **What is loaded after oMLX has answered.** Only Berth's own loads are shown up to the moment state is sent.
- **The draft of such a model.** State names the model only.
- **A load that oMLX has accepted and not begun**, when Berth has given it up by then. oMLX loads one model at a time, and Berth asks for one at a time, so this happens only when something else loads a model there too.
- **A pinned model that oMLX may load while it starts.** As long as it does not listen, Berth takes it for not running. Whether it loads them before it listens has not been read. Berth asks the operator to unpin models.

ModelHarbor's agent still reads oMLX itself, and its check before a removal stops at a model it finds there, when oMLX is among its engines and answers. That it uses `others` instead is its [issue 321](https://github.com/cmacnichol/ModelHarbor/issues/321).

**Seen with ModelHarbor's own code** (its `origin/main` at 87a807c, service, listener and copy worker on temporary data, on Windows, with a fake `llama-server`): inventory, a copy with its progress, a load with a projector and with a draft, a refusal with its reason, an alias that moves while loaded, and warm and cold requests with the agent gone. Then, with `berth serve` between its listener and its state adapter: it reads workloads, a load and its draft; its check before a removal refuses for a workload, a load and a draft, passes after a release, and refuses when Berth has stopped. With its `origin/main` of 2026-12-23 (2f4a629), its state adapter reads two idle loads of one alias as idle, and a request to one of them as one use; before, they read as busy without end. With the change for its issue 276, `berth serve` and its service, agent and copy worker: when the service goes silent after the first changed file of an update or a removal, Berth refuses the load, and without the release it loads from the old path; an idle loaded model stays loaded, and its files stay as they are; a request during an update is held and answered from the new revision.

**Seen on the inference host on 2026-12-23**, as the provisioning repo recorded it: Berth as a launchd service, at ff7a89a and then ad6a225, with ModelHarbor's own agent and real engines, one request at a time.

- **A small vision model with its projector, on `llama-server`**: the answer about a page image came after 13.1 s with the load, and after 1.5 s the next time. The engine's process held 2.2 GB.
- **An MLX chat model of 17 GB, on `mlx-serve`**: its files were copied to the serving tier for the request, while Berth held it. The answer of 32 tokens came after 59.8 s with the copy and the load, and the next one after 0.6 s. The host's wired memory rose by 17.4 GB, where Berth counted 24.8.

**Seen on macOS on 2026-12-25** with a test ModelHarbor, service and agent at 1d7d11b with data of their own, and `llama-server`, `mlx-serve` and oMLX 0.8.9 behind a test Berth at 37baae2:

| Question | Seen |
|---|---|
| A model that is new to oMLX | Held while it was copied, then one rescan, then the answer. Idle models were unloaded for it, a busy one finished its answer first, and beside a resident one it was refused with the reason. **Every rescan came from Berth**: oMLX's log had as many as Berth had asked for |
| What ModelHarbor protects | The loaded model and its draft, and what a workload points to. The draft was free again once the model ran without it |
| An update the user started | An idle model was released, unloaded, replaced, and loaded from the new revision with the next request. A busy one was refused with "has a request in flight", finished, and went on answering as `outdated` until the next try |
| An update that starts by itself | It waits while the model is loaded. ModelHarbor's inventory leaves the model out meanwhile, and **Berth went on answering for it**, with its name in the model list. Unload it, or reload it in Berth, and the update goes through |
| A removal | The same rules. A build that two engines had loaded at once was unloaded from both. oMLX's list went on working after the files and the folder of links were gone |
| A folder of links (`mlx-views`) | oMLX, with that folder as its second model folder, and `mlx-serve` both load a build from it |
| The service or the agent away | Loaded models answer, and models on the serving tier load from the kept inventory, also after a restart of Berth. One that still has to be copied gets `503` at the end of the hold |
| One model asked for and unloaded again and again for 45 s, while its update ran | No load failed. **For 5 s, 187 quick requests were refused with `503`** instead of being held: ModelHarbor still took the model for loaded and answered prepare with a refusal (issue 120). For a second model, at the same time, every request was answered. Since 2026-12-26 ModelHarbor answers "preparing" for such a wait ([its issue 334](https://github.com/cmacnichol/ModelHarbor/issues/334)), and Berth holds a request for that. Not run again since |

Not tried: the service going away between a release and the change of the files, with a real engine. It was run on Windows with a fake one.

### The catalog's words

Built on 2026-12-25: `src/berth/plain_text.py`. The reason of a refusal is free text. In ModelHarbor it can be the raw error of a transfer that failed, with folders, addresses and whatever else the error holds. It goes to the log twice, with the load and with the request, to `failed` and `events` in state, and to the client. Until then only some folders were taken out of it.

| Question | Choice | Why |
|---|---|---|
| What is let through | Plain words, numbers with a unit, names of model files (`.gguf`, `.safetensors`, `.json`) without their folder, and the aliases of the load and of the last inventory. `...` stands for the rest. When nothing is left, Berth says that there is a reason it does not show. Not chosen: a longer list of what is taken out, because it is never complete. A folder can have spaces, a key looks like anything, and an address can be any name. Nor was: a fixed sentence whenever something had to go, because "no room for `model.gguf`" helps without the folder | What Berth does not recognise stays out. A reason that loses a harmless word is still readable, and the catalog has all of it |
| Words with a hyphen or a slash | Left out, like `coder-large` when it is no alias that Berth knows, except four that reasons use: `read-only`, `one-time`, `high-water` and `input/output` | Most of them are names of hosts, accounts and models, or parts of a path |
| A folder with spaces | In quotation marks, all of it is left out. Without, everything up to its last `/` or `\` | An error of the system quotes its paths |
| Does a client get less than the operator? | No, the log, state and the client have the same text. Not chosen: only "the catalog refuses" for the client | It says whether waiting for an approval helps. The client can list the aliases in it anyway, and the log may not hold more either |
| An answer that Berth cannot use | The problem names the fields of the contract and the roles Berth knows. For any other name in the answer, the place ends before it, or it says "a name" | The catalog could have put a path where a role belongs. This text too is in the log, in state, and in a client's answer when the hold ends |

What the filter cannot tell from a plain word is shown: the name of a host or an account that is one word of letters, what follows the last space of a folder without quotation marks, and a key of up to 20 letters and nothing else. Names that the contract defines are shown as they come: an alias, a revision, a format, the role of a dependency and the time of the inventory.

## Splash behind Berth

Built on 2026-12-27 (issue 111): `src/berth/splash.py` has the support profile and the command line, `src/berth/splash_program.py` the rest. What a real 1.9.2 does behind Berth is in "The support profiles with real engines", and what it did by itself in "What Splash does" (issue 113); **seen** below means seen there, **read** means read in its source or documentation.

| Question | Choice | Why |
|---|---|---|
| How it runs | One process per loaded model, as `mlx-serve` | Berth then counts, watches and stops it. Through oMLX it would do none of that |
| The model's name | `--model berth/model`, which Berth puts in each request | It takes only the form `owner/name` and answers `404` to another name (seen). An alias need not have that form |
| Draft | Always named. `drafting` is on without being asked for, `false` is refused, and so is a name with no draft to name | It always drafts (read), and would take a draft from the cache of its `HOME` by itself (seen). A setting that has one value need not be written (2026-12-28, in place of `drafting: true` on every name). So the host config need not list `drafting` in the engine's `settings` |
| A GGUF model's draft | A folder, so the draft's kind is the engine's and not the model's | DFlash2 drafts are folders |
| Memory | `--max-memory` is what is reserved less `overhead_gb`. Splash chooses what it reads from the SSD (owner, 2026-12-28, in place of the whole model in memory, decided on 2026-12-25) | Some of its models are made to run so: the trial saw an 11 GB table stay on the SSD with room to spare, and experts stream under a tight cap. Berth reserves the size of the files unless `memory_gb` says less |
| A context cut for memory | The load fails, when `/status` has a context below the one asked and `context_bounds.bound` = `memory`. A start with `streamed_experts` is taken, and logged | The context is what the profile asked for. Reading from the SSD changes speed only |
| Why it did not start | Berth looks in what Splash wrote for a context that is too long, too little memory, a model or a draft it cannot run, and says that in its own words. When it finds none, the reason names them all and the log has the output | The exit code is 1 for most of them, and its messages hold paths (seen) |
| A context above the family's limit | The load fails | Splash does not cut it (read) |
| `overhead_gb` | 2 by default | The server is 0.4 to 0.65 GB outside `--max-memory` (seen). With 0 nothing would be left for it |
| Ready | `/ready`, not `/health` | `/health` stays `200` while it starts a failed engine again (seen) |
| Which requests run | `active_requests` and the requests its server has admitted, and only from a fresh status | A prompt being read is listed (seen) |
| Key | A random one for each instance, in the environment | Without one every route is open (seen) |
| A crash of Berth | `SPLASH_APP_PID` is Berth's process, beside Berth's own cleanup | It then stops by itself (seen) |
| `Origin` | `--allowed-origin '*'` | It refuses a request with an `Origin` it does not know (read), and Berth passes the client's on. A request still needs the key |
| Prompt cache | The engine's `prompt_cache`, `persistent` by default, with 32 GiB; a profile may only lower it. It is a load setting | The project owner's decision (2026-12-28, issue 170): without it every unload, eviction or restart reads each long prompt again. The host is trusted, so prompt data on its disk is accepted. This replaces "off at first" of issue 111. **Not chosen**: off by default; a setting of a profile alone, so that each model had to be set |
| The cache's folder | `splash-prompt-cache` in `data_dir`, one for all Splash engines. Splash makes it, Berth only narrows its rights | Splash leaves a folder out of Time Machine only when it makes it (read). One folder is easy to find and delete. Its namespaces keep models apart (read) |
| A cache left behind | A warning at each start. Berth deletes nothing | **Not chosen**: deleting it when no engine is `persistent`, which a mistake in the host config would do at once, and a "Clear cache" action, which has to know that no instance uses the folder |
| Cache salt per client | Not built | Berth changes only the model's name in a request. Clients share cached beginnings on disk as they do in memory |
| Stopping | `SIGTERM`, and a kill after 10 s, or 30 s with a persistent cache, and on macOS always after 60 s, or when the time of a stop of Berth is over ("Engine instances") | With requests running it took 5.6 s at most with the cache off (seen). By its source it finishes requests for 5 s, then gives its engine 15 s, of which up to 8 go to writing the cache; its engine takes the signal from its server alone, so the signal to the whole group does not cut this short (read) |

**Not done**: a loaded model whose engine Splash is starting again stays loaded in Berth, and requests get its `503` `engine_recovering` until the new one is ready, which took under 2 s (seen). Its release is not read from a running one: State shows what the program says with `--version`.

## What `llama-server` does

Seen on 2026-12-22 on Windows 11 x64, CPU only, with the `llama-server` that LM Studio ships in its llama.cpp 2.27.1 runtime (it reports `b1-1a064ab`). That is LM Studio's own build. Seen again on 2026-12-22 on macOS 27.2 on Apple silicon with Homebrew's `llama-server` 1.2.0 (build 13368, `b13368-7b923e60a`), a chat model in two GGUF shards and a small embedding model: `tests/test_real_llama_server.py` passes, and the rows marked macOS were seen there. Seen again on 2026-12-24 on Ubuntu 24.04 with llama.cpp's own x64 build b13683, on a processor without SSSE3, SSE4 or AVX: the same tests pass, and the rows marked Linux were seen there. Seen again on 2026-12-25 on Windows 11 with LM Studio's 2.27.1 (CPU) and 2.86.1 (ROCm, `59b7165`): the same tests pass.

| Question | Seen |
|---|---|
| Health while starting | Connections are refused, then `GET /health` gives `503` with `{"error":{"message":"Loading model","type":"unavailable_error","code":503}}`. Every other request gets the same `503`, so Berth must not forward before the engine is ready |
| Health when ready | `200` with `{"status":"ok"}`. Only `200` counts as ready |
| A port in use | It exits, but **on Windows it often starts all the same**: two instances then share one port. Berth checks the port itself |
| Environment variables | `LLAMA_API_KEY` makes it refuse Berth's requests with `401`, and `LLAMA_ARG_…` sets any option. Berth starts it without any `LLAMA_` variable |
| Spelling of options | `_` counts as `-` in a long option: `--kv_unified` works. `--name=value` is an error |
| An option it does not know (Linux) | Ends the start with exit code 1, and its output names the option. **Options go away**: b13683 has no `--no-mmap` any more, but `--load-mode none` |
| What it prints | At the default level, **parts of requests**: text of a request that is not valid JSON, and a grammar it cannot read |
| A failed load | The process exits with a non-zero code. Health cannot tell this from "not started", so the process has to be watched too |
| Is `--ctx-size` split across `--parallel`? | Yes: 4096 with 4 parallel gives each request 1024. Berth passes context length × parallel requests. Each share is rounded up to a multiple of 256 (1000 became 1024) |
| When is it not split? | With `--kv-unified`, or when `--parallel` is left out (it then takes 4): every request may use the whole 4096, but all share it. Berth always passes `--parallel` |
| Embeddings | Needs `--embeddings`. Without it a chat model answers `501`, and an embedding model crashed the process at start |
| Rerank | Needs `--rerank`; without it `501`. Run on 2026-12-25 through Berth with a small rerank model (37 MB, trained on 8192), on Windows with both builds: the right document came first of four, `top_n` is kept to, and documents of 2321 and 6102 tokens are taken |
| Long inputs for either | One input must fit in `--ubatch-size`, 512 by default, or it gets `500`, with b13683 `400`. Berth passes the context length as both `--batch-size` and `--ubatch-size` ([configuration.md](configuration.md)). Inputs over 2048 tokens were run on 2026-12-25 on Windows with both builds, through Berth with a context of 8192 and an embedding model trained on that: 2404 and 5138 tokens gave a vector, also in a list, and 8551 got `500`, "increase the physical batch size". It costs memory: see "Measured memory" |
| A context above the model's own (macOS) | **Taken without an error, and cut to the model's length**: `--ctx-size 8192` for a model trained on 2048 gives its slot 2048 in `GET /slots`. A longer input then gets `400` with `exceed_context_size_error`. Berth reads `n_ctx` there once the engine is ready; when it is below the profile's, it logs one warning and reports it as `context_cut_to` in state. An input above the whole context gets `500`, "increase the physical batch size". On Windows with 2.27.1 too: a profile of 8192 was cut to 2048 and reported as `context_cut_to`. Embedding inputs of 2605 and 6005 tokens got `400` with `exceed_context_size_error` |
| Endpoints | `/v1/chat/completions`, `/v1/completions`, `/v1/responses`, `/v1/embeddings` and `/v1/rerank` all answer |
| Another task's request | An engine started for embeddings or rerank answers chat with `500`. Berth's own `400` is clearer |
| The `model` field | Ignored: any name is answered. Chat answers carry the `--alias` name, embeddings repeat the name in the request |
| A streamed answer | `200` is sent at once, before the prompt is processed. Then nothing, 13 s in one run, until the first token. A prompt that is too long still gets a `400`. `--sse-ping-interval` sends an empty comment line during the wait: seen at 1 s and 2 s, the default is 30 s. With `return_progress` in the request, `prompt_progress` events come during the wait too, and on `/v1/responses` the events `response.created` and `response.in_progress` with them |
| Client leaves a streamed answer | The engine stops within a second |
| `SIGTERM` (macOS) | Ends it in 0.2 s, also during an answer. The stream then ends with an error event, "server is shutting down" (`503`), and no `[DONE]`. Berth reports the load as failed with exit code 0, and the next request starts it again |
| `SIGTERM` (Linux) | Ends it within 0.1 s, idle or during one or two answers, with the same end of the stream. **While it reads a prompt, only after the batch it is at**, 2048 tokens by default: up to 37 s on two slow processor cores, 5 s with `--batch-size 512` and 0.5 s with `128`. Berth kills it after 10 s, and nothing is lost |
| A split model in the Hugging Face cache (macOS) | The shards in `snapshots/` are links into `blobs/`, named by their hash. Berth gives the engine the registered path, so it finds the second shard by name. The model folder has to hold both, as the repository's own folder `models--<owner>--<name>` does |
| Client leaves an answer that is not streamed | **The engine does not notice and generates the whole answer**, also when called without Berth. Its slot stays busy until then |
| `--model-draft` | Turns drafting on by itself only for a draft whose metadata says what kind it is, by its source MTP and DFlash. With an ordinary smaller model the engine loads it, does not use it and does not say so. That kind needs `--spec-type draft-simple` as well, which crashed the engine without a draft |
| `--ple` | Read in its source at commit 96585a55b on 2027-01-01, **not run**. Another name for `--shard`: a list of more GGUF files of the model, separated by commas, with quotes as in CSV, where two quotation marks stand for one. A path without a comma or quotation mark needs none. A file that holds nothing but `per_layer_token_embd.weight` may have any name, and a split numbering in it is ignored. It takes the place of such a table in the model's own files |
| Is the draft used? | `GET /slots` has `speculative` for each slot. A draft with another vocabulary is loaded and not used: `speculative` is false. An answer has `draft_n` under `timings` when it was drafted |
| Requests running | `GET /slots` shows `is_processing` for each slot. Berth counts for itself and asks only after a dropped request that was not streamed. The answer can take seconds while a prompt is read (4 s seen), and with `--no-slots` it is `501` |

## What `mlx-serve` does

Built on 2026-12-23 (issue 54), for MLX models and chat, with the catalog's models since issue 59, embeddings since issue 57 and drafts since issue 58: `src/berth/mlx_serve.py` has the support profile and the command line, and `src/berth/mlx_serve_program.py` the rest. **All of it but images has run behind Berth with a real one on 2026-12-25**, by [mlx-serve-check.md](mlx-serve-check.md); what that showed is below the table. The facts below are from two places:

- **Read** on 2026-12-23 in the documentation and source of [mlx-serve](https://github.com/ddalcu/mlx-serve) 26.12.6 (commit a00efdb).
- **Seen** on the same day on a Mac without Berth, with 26.12.6, one small embedding model, one small chat model (files of 3.6 GB) and a draft for it (issue 55). Times are examples from a few runs.

| Question | Answer | |
|---|---|---|
| Health | No answer at first, `503` while it loads and warms up, then `200`. Ready after 2.3 s and 4.7 s the first time, and 0.25 s to 0.45 s later | Seen |
| | The first load of a model by a new build also compiles its kernels before it is ready | Read |
| Listen address | Every address, unless `--host` is given. It takes an IPv4 address or `localhost`, no IPv6 | Read |
| Spelling of options | By exact name, with the value as the next argument. `--name=value` and unknown options end it with exit code 1. Of one given twice, the last counts | Read |
| Log | A file in its `HOME`, unless `--log-file off`. The output has the model's full path | Read |
| | Nothing was written to `HOME` with `--log-file off` | Seen |
| | **Its output has the first 80 characters of each prompt**, and the text of very short answers. With `--log-level warn` it has neither, and still says why a start failed | Seen |
| Key | With `--api-key-env` alone, requests from the same host need no key. With `--api-key-strict` too, every route needs it but `/health`, the page and the metrics included (2026-12-29) | Seen |
| `HOME` | Below `~/.mlx-serve` it finds models, plugins, cloud providers, and `model-settings.json`. Without a `HOME` it uses `/tmp` | Read |
| | **`model-settings.json` goes before the command line**: a context and a draft for the model in it were used in spite of `--ctx-size` | Seen |
| Environment | More than 100 variables, not all with the prefix `MLX_SERVE_`: options, an API key, a file to write requests to | Read |
| Drafts | With `--drafter`, a draft made for another model ended the start with exit code 1 | Seen |
| | Some models bring a draft in the folder `drafter` inside their own, which is loaded by itself unless `--no-drafter` is given | Read |
| | A Gemma assistant put there was not loaded | Seen |
| | `--no-drafter` overrides `--drafter`, in any order. With `--drafter`, the model's folder is not searched | Read |
| | For some models `--drafter` is skipped with a warning in the log, and the model is served without the draft | Read |
| | `/props` has the kind of the loaded draft as `drafter` under `settings`: `none`, `dflash` or `assistant`. With `--engine ane` it is always `none` | Read |
| | **Loaded is not used.** A DFlash draft is used by itself. A Gemma assistant is not when the model is a mixture of experts (`is_moe` in the `meta` of `/v1/models`), or when it has its own MTP in use (`mtp.default_on` under `settings` in `/props`). Then only a request with `enable_drafter`, or with `enable_mtp` off, uses it | Read |
| | It also drafts with the model's own MTP and with repeated text (PLD), both on by default. Neither loads a second model | Read |
| Context | `--ctx-size` is for one request, prompt and answer: two at once each got it whole. A longer prompt gets `400` | Seen |
| | Above the model's own length it is cut. `/props` has the length in force as `n_ctx` under `default_generation_settings`; its `ctx_size` stays what was asked for | Seen |
| The `model` field | Any name is answered, and the answer has the name that was sent | Seen |
| Embeddings | No option at the start: it sees in the model's files how to answer. It does not check that the model was made for them | Read |
| | Each input may have the tokens that `--embedding-max-length` says, and never more than the model's own length, which counts without the option. **`--ctx-size` does not matter.** A longer input gets `400` with its place in the list, before any work | Read |
| | `GET /v1/models` has the length in force as `embedding_max_length` in the `meta` of the loaded model, but only for one whose files say that it is for embeddings. For any other it is `null`, whatever the length, though the limit is the same | Read |
| | A model of 0.6B for embeddings had `null` there. With more asked for than it has, `context_length` beside it was the model's own length, and `context_source` was `launch_flag_clamped` | Seen |
| | One request is worked on at a time | Read |
| Rerank | It has no endpoint for it | Read |
| Prefix cache | Kept in memory: 2 GB, or one whole session where that is larger, on several kinds of model. `--prefix-cache-mem` limits it | Read |
| Memory | An embedding model with files of 1.2 GB took 4.9 GB at its peak. The chat model took 3.1 GB when ready, and 7.3 GB at its peak with prompts of up to 53,000 tokens and a prefix cache of 2 GB | Seen |
| Requests running | `requests_running` in `GET /metrics.json`, with `--metrics`. **It is counted about every 2 s**, and the last count is given until then: it was 0 for a busy engine and 1 for an idle one. `live_sampled_ms` beside it changes with each count. It has chat requests also while the prompt is read | Seen |
| | `requests_waiting` has those in the engine's own queue. `live_sampled_ms` is written after both | Read |
| | It stayed 0 while embeddings were computed | Seen |
| Client leaves | A chat answer is cancelled within about 20 ms, streamed or not. While the prompt was read it was noticed only about 5 s after the request had come | Seen |
| | Embeddings were computed to the end | Seen |
| A chat stream | The role comes at once, before the prompt is read, then a comment line every 5 s. `/v1/responses` starts with `response.created` and `response.in_progress`, and `/v1/completions` with nothing. Berth does not take any of these for the beginning of the answer | Seen |
| `SIGTERM` | Ended after 1.3 s to 2.5 s, idle or with a chat answer in progress, which it cut off. With embeddings in progress it finished them first: 24.8 s. Exit code 0 | Seen |
| | It waits up to 30 s for its connections | Read |

**Seen behind Berth on 2026-12-25**, with a small chat model, one of 3.6 GB with its Gemma assistant, and an embedding model:

| Question | Seen |
|---|---|
| Load and unload | Ready after 0.3 s to 1.7 s. An unload took 2 s, and waited for a running answer |
| A client that leaves | A streamed answer: the place was free at once. One that was not streamed: after 3 s. While a prompt of 86,000 tokens was read: about 5 s after the client had left |
| A context above the model's own | Cut to the model's length for chat, with `context_cut_to` and one warning. For embeddings Berth did not notice (issue 117) |
| A prompt or input above the context | `400` with both numbers |
| Embeddings nobody waits for | Computed to the end: 1 in flight for 20 s after the client had left. An unload waited for it. When Berth stopped, it killed the engine after 10 s |
| A Gemma assistant | `drafter` is `assistant`, `default_on` of `mtp` false, and it is used, also without `no-mtp`. With it 4000 tokens took as long as without it, 17.3 s |
| A draft for another model, a broken model, an unknown option | `502` with exit code 1 and no path, each time, and no process left |
| After a crash of Berth | One engine ran on, and the next start ended it |
| A model or draft of the catalog's | Also from a folder of links, which ModelHarbor makes for some builds, and with a draft that the user had set to Allowed for `mlx-serve` |
| Beside `llama-server` and oMLX | Three answers at the same time inside one budget. An idle model on one engine made room for one on another, and a busy one finished first |
| The log | No prompt, answer, key or path. The account got no `~/.mlx-serve` |

What Berth makes of it:

- **One process per model**, `mlx-serve --model <folder>`. Not chosen: its server for a folder of models, which loads and evicts by itself, so that two programs would decide what is in memory.
- **MLX only.** It can run GGUF models too, with a llama.cpp inside. `llama-server` does that here.
- **It takes room from the same part of the budget as `llama-server`.** A model on one is evicted for a model on the other. oMLX keeps its pool, unless it shares the budget too.
- **The parallel requests are no load setting**: the engine is not told, and names that differ in it share a load.
- **A `HOME` of its own**, one folder in Berth's data folder for all its instances. The account's own `~/.mlx-serve` could otherwise change the context, load a draft or a plugin, or send requests to a cloud provider. Berth makes the folder when it is missing and never empties it: with the options the template allows the engine keeps nothing there that it needs again, and Berth deletes no files that it did not write. Not chosen: a new folder for each start, which a crash would leave behind.
- **A key for each instance** (issue 168), random, in the environment and never in an argument. Without one, any program on the host could use the engine past the queue and the budget, and have it load or download models. `--api-key-strict` is needed because the engine otherwise trusts its own host. Seen with a real 26.12.6 on 2026-12-29, for chat, embeddings and images: refused without the key, the client's own keys not passed on, the count of `/metrics.json` read after a client left, a picture made and one changed with a form, and the key in no command line, log or file. Not chosen: `--api-key-file`, which would leave a secret on the disk after a crash.
- **A list of variables it gets**, where `llama-server` gets all but its own. Their names have no common prefix, and a program that lacks one fails where it is seen, while an option set by accident does not show.
- **`--no-plugins` is always passed** too, and `--no-drafter` with every load that has no draft. A draft that nobody asked for would be a second model in memory. Berth's estimate counts every file in the model's folder, also those of such a draft.
- **Chat, embeddings, images, video, speech or transcription.** See "Images on `mlx-serve`", "Video on `mlx-serve`", "Speech on `mlx-serve` and oMLX" and "Transcription". Rerank is refused with the reason, also when a workload inherits it.
- **`drafting` is for a draft model only** (issue 58). MTP and PLD stay as the engine's and the profile's options set them: they load no second model, so there is nothing to count or to choose.
- **A load fails when the engine does not use its draft**, as on the other engines, and never becomes a load without one. Berth asks once the engine is ready. A Gemma assistant that is loaded but left to each request to ask for counts as not used: it would take memory and make nothing faster. Not chosen: to serve such a load all the same, because the engine names a draft. Nor to put `enable_drafter` into the requests, of which Berth changes only the model's name.
- **One engine for chat and embeddings** (issue 57). `tasks` has both unless the host config says otherwise, because they need the same settings. Not chosen: chat alone unless given, as before. Each host would have to change its config for what the other engine types do without. One of the two can still be given, such as an engine for embeddings alone with a smaller `overhead_gb`.
- **The context length is what one input may use** for embeddings: Berth passes it as `--embedding-max-length`. Not chosen: leaving it to the model's own length. The setting would then do nothing, and a long input could take more memory than the operator allows.
- **A dropped request for embeddings keeps its place until the engine has answered it.** The engine computes to the end for nobody, and its count says 0 meanwhile, so asking it would make a busy model look idle. Instead Berth leaves its own connection to the engine open when the client goes, waits for the answer and throws it away. An unload waits for it too; when Berth stops it does not. Not chosen: freeing the place at once, as for images, which stop by themselves. The next request would wait inside the engine, and the model could be evicted while it works. Nor a small request of Berth's own that waits behind the dropped one, which would rest on the engine's order.
- **A dropped request keeps its place until the engine is done with it** (issue 56). Berth asks for the engine's count and waits until it has made a new one, because the old one may miss a request that runs. Those in the engine's own queue count too. An engine that gives no count, or makes no new one within 10 s, is not taken for idle: the place stays taken and Berth asks again. With a real one the place was free 1 s after a client had left an answer, and 5 s after it had left while the prompt was read. Not chosen: to take the count at once and only wait longer before the first question, which depends on how often the engine counts.
- **`--metrics` is always passed.**
- **A context that the engine cuts** is one warning in the log and `context_cut_to` in state, as for `llama-server`. For embeddings Berth reads `embedding_max_length`, and `context_length` when that is `null` (issue 117). Both come from the same number, because the engine gets the context length of the profile for both.
- **`--log-level warn` is in the example and not demanded.** Berth throws the output away once the engine is ready, and before that no client has sent anything.
- **Stopping has the time that every engine gets** before Berth kills it ("Engine instances"). Berth lets the requests of an engine end first, except when it stops itself and they take too long. Nothing is lost then, because the engine writes nothing to disk.
- **The catalog's MLX models need nothing of their own** (issue 59). The engine is given the path from prepare, so a new model needs no rescan and unloads nothing else, unlike on oMLX. ModelHarbor lists an MLX model for `omlx` unless it knows better or the user sets `mlx-serve` to Allowed. Berth serves it here when a workload, a model default or `default_engine` names the engine, or by that suggestion ("Which engine"). One has run with ModelHarbor's own agent, in a workload that names the engine ("The catalog source").
- **Nor do the catalog's drafts.** Prepare gives the draft's folder, and Berth passes it as `--drafter`. By its source on 2026-12-24, ModelHarbor lists an MLX draft for `omlx`, and for `mlx-serve` only when the user sets that type to Allowed on the draft or its registry names it. A draft in the model's own files is always for `omlx` only. Berth then does not pick it by itself, and the engine profile has to name it. Not chosen: taking a draft for `omlx` as one for `mlx-serve` too, because each engine uses only some kinds of draft, and nothing in the inventory says which kind it is.

### Images on `mlx-serve`

**Decided by the owner on 2026-12-23, and built (issues 70, 71 and 72).** It ran with a real 26.12.6 on macOS on 2026-12-29, with FLUX.2 klein 4B and Qwen-Image-2.1 Turbo, both 8-bit, registered in Berth, and `w8a8` on:

| Seen through Berth | FLUX.2 klein | Qwen-Image Turbo |
|---|---|---|
| First 1024x1024 picture, with loading | 4.9 s | 12.2 s |
| The next one | 3.6 s | 7.2 s |
| A picture changed through the edits endpoint | 7.4 s | Not tried |
| In memory after a picture | 17 GB, later 8 | 23 GB |

A stream gave `progress` events and one `complete`. Of two requests at once, one waited in Berth. When a client left, streamed or not, the place was free at once and the next picture took half a second longer. The engine gave its version, a request naming adapter files was refused, and no words of a prompt were in Berth's log. Other small models ran on the host for part of that time. Not run: the rest of [mlx-serve-images-check.md](mlx-serve-images-check.md) (issues 69 and 73), such as the most memory a picture takes, the largest sizes, the idle unload, a chat model beside it, and the catalog's models.

`mlx-serve` is the first engine for the task `images`: making pictures, from text or by changing a picture the client sends. The facts were read in the source and documentation of 26.12.6 on 2026-12-23, and those about the size, variations, previews and refusals for memory on 2026-12-27:

| Question | Answer |
|---|---|
| Endpoints | `POST /v1/images/generations` takes JSON. `POST /v1/images/edits` takes a multipart form only, and is turned into the same JSON inside the engine |
| Editing | A generations request with `mode: "edit"`, the picture in `image` and more in `ref_images`, both as base64. The model has to be able to: FLUX.2 klein and Qwen-Image-2.1 are, when their files have what it takes |
| Variation | A generations request with `image` and `mode: "variation"`, or no `mode` at all: a new picture that starts from the one given. `strength` is above 0 and up to 1, 0.6 when left out. `ref_images` is refused here |
| Answer | One PNG, as `{"created":0,"data":[{"b64_json":...}]}`, with no `model`. No handling of `n`, `response_format` or `output_format` was found for generations. The edit form refuses `n` above 1, `response_format: url`, an `output_format` other than `png`, `mask` and `stream` |
| Streaming | With `stream: true`, events of the types `progress`, `complete` and `error`. They are not OpenAI's. With `preview: true` as well, the `progress` of each step has a small JPEG in `preview`, for FLUX.2, Qwen-Image and most other models |
| Adapters | `lora_path` and `lora_paths` name files on the engine's disk. They are taken from clients on the same machine only, and every request that comes through Berth looks like one. The engine finds the two names by searching the text of the body, so also inside nested values |
| Size of a picture | `size`, as `<width>x<height>`. A size that the model cannot make is changed and not refused: each side to 256 to 1536 in steps of 32 for FLUX.2 klein, and to 256 to 2048 in steps of 16 for Qwen-Image-2.1, whose edits go down to 32 in steps of 32. The answer does not say so. A size it cannot read counts as none: 1024x1024, or for an edit the shape of its first picture (FLUX.2) or its last (Qwen-Image) |
| Order | One image at a time. More wait in the engine, and its count of running requests has neither |
| A client that leaves | Noticed before the job starts, between steps and after the last one. The job then ends without an answer, streamed or not |
| Which models | It goes by `model_type` in `config.json`, by `model_index.json`, or for FLUX.2 by the names in `transformer/`. The FLUX.2 klein 4B 4-bit packs have no `config.json` anywhere |
| Start | With `--model <folder>`, as for chat. Without the warm-up |
| Memory | For Qwen-Image-2.1, its tests give a peak above the weights of 4.4 GiB at 1024×1024 and 11.85 GiB at 2048×2048. An edit takes more with each picture. For Qwen-Image it compares what a request needs with the free memory of the GPU, and refuses one that is too large with `400`. For FLUX.2 klein it does not look at the request: only the largest size limits it |
| `--w8a8` | On by itself with an M5-class GPU and 64 GB of memory. Faster and slightly lossy. A 4-bit model then takes more memory than its files |

What Berth makes of it:

| Question | Choice | Why |
|---|---|---|
| Who asks | Clients call Berth directly | The LLM gateway has no image endpoints |
| Task | One, `images`, for generating and editing | One load does both |
| First models | FLUX.2 klein 4B, then Qwen-Image-2.1 Turbo. Registered models first, the catalog's in a ticket of their own | |
| Host config | An `mlx-serve` engine gets a setting `tasks`: `[images]` for one that makes images. Without it, an engine is for text. One for images has no context length, in its host config or its settings, and does not offer `context_length`, `parallel` or `drafting`. A workload names that engine and `task: images`. Not chosen: one engine for both, with a context length that means nothing for images | The two need different overheads, and a setting that does nothing is refused |
| One image at a time | Berth forwards one request per load, and the rest queue in Berth | In the engine's own queue Berth could not see them |
| Requests and answers | Passed on as they are, `model` aside. The differences from OpenAI are documented. Not chosen: translating the events and fields, or refusing them | Berth stays out of what the engine can do, which changes with its versions |
| Adapters | A request that has `lora_path` or `lora_paths` anywhere gets `400` from Berth. **This is the one exception to reading only `model`** | Any client with an inference key could otherwise learn which files exist on the host, and have them loaded. The model would also not answer as the one that is registered. A longer name that ends in a quote and one of the two, such as `x\"lora_path`, is refused as well: a search of the text finds it |
| Memory | The estimate of today, with an `overhead_gb` of its own for the largest image the operator wants. Not chosen: an estimate per request | It needs no new rules. The engine limits the size of every picture. One that still has no room is refused for Qwen-Image, and the client gets that error. For FLUX.2 klein nothing refuses it, so `overhead_gb` has to cover its largest size |
| `--w8a8` | The operator's choice, in the engine's options. The example has `no-w8a8` until both are measured | The estimate starts from the size of the files |
| Hold limit | The same as for every model. Looked at again after the trial | How long an image takes there is not known |
| A dropped request | Its place is free at once, and Berth does not ask the engine | The engine's count leaves images out, and it stops by itself. At worst the next request waits in the engine for a moment, or an unload ends work that nobody waits for |
| MLX folder check | A folder without `config.json` is also a model when its `transformer/` and `vae/` each hold a `.safetensors` file | Only names are looked at, as before |
| OpenAI's edit endpoint | The form is passed on. Berth replaces the part `model` and refuses the parts that name adapters. Not chosen: turning it into JSON | The engine does that already |
| Which forms | Only those that can be read in one way: nothing before the first part or after the last, the boundary nowhere else, and in each part one `Content-Disposition` with the name first and in quotes, and nothing after it but a file name. A backslash in either is refused. Not chosen: a general form parser | `mlx-serve` takes the boundary at any place and the first `name=` it finds. **oMLX takes the last**, so a part with two names could have named a model past Berth (found in the review of pull request 215, before a release had transcription). Where the two read a form differently, a part that Berth has not seen could name a file. The official `openai` client's forms pass (tried with 3.76.1) |
| Web UI | It sets up workloads for images and makes none | It uses the management API only |

### Video on `mlx-serve`

Built on 2026-12-28, on the pattern of images, and run with LTX-2.5 on macOS: [2026-12-28-mlx-serve-video.md](research/2026-12-28-mlx-serve-video.md) has what was measured. It ran again on 2026-12-29 with the key that each `mlx-serve` gets: without it the engine answered `401`.

| Question | Choice | Why |
|---|---|---|
| Which engine | `mlx-serve`. Not chosen: Rapid-MLX ([issue 194](https://github.com/cmacnichol/Berth/issues/194)), which answers with a job and keeps the file | One request that stays open fits what Berth does already: holding, one budget, a place that is free when the client leaves. It loads a model by its folder, so the catalog's work. Jobs would need a second endpoint, a table and a rule for when a model is idle |
| Task | One of its own, `video`, on an engine of its own | It needs far more memory than images |
| The answer | Passed on as it comes, and never held. Berth reads only its short lines, to see an error. Not chosen: reading it as every other answer is | It has no name of a model to replace. Reading 900 MB took 8 s and stopped every other request for up to 4 s, and Berth held all of it in memory |
| An MP4, or OpenAI's `/v1/videos` | Neither. A client that needs them asks the converter, below | Berth does not change what the engine answers, and stores no answer |
| A request that leaves, adapters, one at a time | As for images | The engine does the same |

### Speech on `mlx-serve` and oMLX

Built on 2026-12-31 (issue 209), on the pattern of video. Both have run with it since: oMLX ("CrispASR", below) and `mlx-serve` ("Speech and transcription with a real `mlx-serve`", below). The facts were read in the source of `mlx-serve` 26.12.6 and oMLX 0.8.9:

| Question | `mlx-serve` | oMLX |
|---|---|---|
| Is a request counted among those that run? | No, as with images: the count of `/metrics.json` leaves it out | Yes, in `active_requests` of `/admin/api/activity` |
| A client that leaves | Noticed before the work starts and, with Qwen3-TTS and Ming-3.0-tts, while it runs: the work ends. **Kokoro looks only once, before it starts, and then finishes the sound for nobody** | Without `stream` it finishes the sound. With it, it stops after the piece it is making |
| At once | One sound. More wait in the engine | One piece of work for the graphics processor. More wait in the engine |
| The answer | A sound, or events with the whole sound in the last one | A sound, whole or in pieces. No events |
| An error in a stream | An event with the `type` `error` | The connection is cut |
| Ready, version, load | As for images: `/health` and `/props` answer | As for every model. The list gives the type `audio_tts` |
| Settings of the engine | The options for context, cache, drafting and sampling are accepted and do nothing. `w8a8` is for images, video and 3D | None of a model's settings reach it |

What Berth makes of it:

| Question | Choice | Why |
|---|---|---|
| Task and endpoint | One task, `speech`, and OpenAI's `POST /v1/audio/speech` | Both engines have that endpoint |
| Which engine | An `mlx-serve` engine of its own with `tasks: [speech]`, or the oMLX that is there | As for images: a setting that does nothing is refused, and the memory needs numbers of its own |
| The answer | Passed on as it comes, and neither held nor changed, by the same way as a video. Berth reads only short lines, to see an error | It has no name of a model. oMLX's sound can be played while it comes, so holding it would lose that |
| Voices, formats and the rest | The engine's. Not chosen: checking or converting them | They differ with each model and version. A converter would need a program such as `ffmpeg` beside Berth |
| A request that leaves, on `mlx-serve` | Its place is free at once, and Berth does not ask the engine | There is no count to ask for, and the engine mostly stops. At worst, with Kokoro, the next request waits in the engine for the rest of a sound, of at most 4,096 characters, or an unload ends work that nobody waits for. Not chosen: keeping the connection open until the answer, as for embeddings. The engine would then never notice that the client has gone, and the models that can stop would not |
| The same on oMLX | The place stays taken until oMLX says that it is done, as for chat | It counts the request and goes on. Freeing the place at once would let Berth unload a model that works, or count its memory as idle |
| Usage | Requests without tokens, as for images | The engines give none |
| Requests that name adapter files | Refused, as for images | `mlx-serve` reads the same names for speech |

Not included: sound effects, music, changing a sound (`/v1/audio/process` of oMLX), a list of voices, and speech from a chat model.

### Transcription

Built on 2026-12-31 (issue 210) for `mlx-serve` and oMLX, with fake engines. Both have run with it since: oMLX ("CrispASR", below) and `mlx-serve` ("Speech and transcription with a real `mlx-serve`", below). What clients can ask of each engine is in [http-api.md](http-api.md#transcription). What follows was read in the source of `mlx-serve` 26.12.6 and oMLX 0.8.9:

| Question | `mlx-serve` | oMLX |
|---|---|---|
| Largest request | 512 MiB for its audio endpoints, so Berth's 128 MB count first. It needs a `Content-Length`, which Berth sends | 100 MB for the recording, a setting (`max_audio_upload_size`). Then `413` |
| How it reads the form | With the loose reader it has for image edits | With the parser of its web framework |
| What is in the answer | No `model` and no `usage`, in any format | No `model`. `usage` with tokens only in the last event of a stream, and with seconds in `diarized_json` |
| Is it among the running requests | Yes, while it writes text. Not while it reads the WAV, computes the sound, or is between two pieces of a recording of over 20 minutes | Yes, but for the moment before a stream in which it reads the file |
| A client that leaves | It ends the work at the next token. The other pieces of a long recording are still begun, and each is ended soon | A stream ends after the piece it is at. An answer that is not streamed is worked out to its end |
| Ready, version, load | As for chat: `/health`, `/props`, `--model <folder>` | Listed as `audio_stt`, by the model's architecture. Loads as any other |
| Second models for times and speakers | Found only in a folder given with `--model-dir`, or the default one in its `HOME`. Berth gives neither | Not used |

| Question | Choice | Why |
|---|---|---|
| Task | One of its own, `transcription`, on an `mlx-serve` engine of its own. No context length, no drafting, one request at a time | As for images. A chat model that hears can do it too, but its context length would mean nothing here |
| The form | Read by the strict reader of image edits, `src/berth/model_part.py`, with every refusal it has, adapters too | `mlx-serve` reads both with the same loose code. The forms of `curl` 8.23.0 and of the `openai` client 3.77.0 pass, also around a recording that has line ends and what looks like a part. A form that contains its own boundary elsewhere does not, and clients pick it at random |
| A large form | Read and changed in one piece, in memory | For 125 MB, finding `model` took about 15 ms and changing it under 50 ms, and Berth's event loop stood still for 63 ms at most (measured on Windows on 2026-12-31). Forms made to be slow took up to 0.34 s. While it is sent, Berth holds the form about twice |
| A client that leaves | The place stays taken until the engine says it is done, as for chat, and unlike images. After the first text of a stream it is free at once | Both engines count it. Where one does not for a moment, the next request waits inside it, or an unload ends work nobody waits for |
| Plain text | Passed on as it comes, without looking for a model's name | What was said can look like JSON |
| The end of a stream | The event `transcript.text.done` | oMLX sends no `[DONE]`. A client that leaves right after it has its answer |
| Limits of the engines, such as WAV only | Documented. Not chosen: converting recordings, or refusing what an engine ignores | Berth stays out of what the engine can do, which changes with its versions |
| The helpers of `mlx-serve` | Not given. Not chosen now: a second model for a load | It would need memory, files from the catalog and a setting of its own |

### Speech and transcription with a real `mlx-serve`

On macOS with Apple silicon, behind Berth, with `mlx-serve` 26.12.6 (issue 223). On 2026-12-31 speech worked as WAV, as PCM and as a stream, with and without a voice, and transcription as `json`, `text` and `verbose_json`.

The memory was measured on 2027-01-01, with `ddalcu/Kokoro-82M-MLX-Serve` (b5899d2, 0.36 GB) and `mlx-community/Qwen3-ASR-0.6B-8bit` (89e96d9, 1.01 GB). It was read about every 20 ms, and the highest value that macOS keeps for a process was read too: the table has the higher of the two. Each length had an engine instance of its own, which was new. The recordings were made with Kokoro.

| Request | Runs | Most memory |
|---|---|---|
| Speech, 480 characters | 2 | 7.2 GB |
| 1,000 characters | 4 | 12.1 GB |
| 2,000 characters | 2 | 12.2 GB |
| 4,000 characters | 2 | 12.2 GB |
| 4,096 characters | 4 | 12.3 GB |
| 4,096 characters with `speed` 0.5 | 1 | 14.1 GB |
| 4,096 characters with `speed` 0.25 | 1 | 18.3 GB |
| Transcription, 10 s | 2 | 2.1 GB |
| 4 minutes, the first recording | 3 | 6.1 GB |
| 4 minutes, eight different recordings one after another | 8 | 8.0 GB, from the fifth on |
| 10 minutes, the first recording | 1 | 7.8 GB |
| 10 minutes, after eight of 4 minutes | 1 | 9.9 GB |

- **The peak of speech levels off** at about 1,000 characters. By the source, Kokoro speaks a long text in windows of at most 510 phonemes and joins the sound. Text without full stops took as much, and one of numbers and capitals less (10.8 GB). Slower speech makes more sound in each window, and takes more.
- **Speech gives nearly all of it back**: 5 s after an answer the engine had 0.5 to 0.7 GB. In the runs of 2026-12-31 it was back within a second or so.
- **Transcription keeps some.** Each new recording of 4 minutes left about 0.5 GB behind, until about 2 GB more were held than before the first. That is the default size of the prefix cache of `mlx-serve`, which is probably what it is. The same recording a second time took only 2.6 GB. An earlier run with 229 s, on 2026-12-31, had seen 4.5 GB.
- **The estimate does not fit these loads.** What one request takes goes with its length and, for speech, its speed, which the client chooses and Berth does not read. So `overhead_gb` or a `memory_gb` has to cover the peak, which is reserved while there is a request ("Counting what a load uses").

What the example host config reserves (owner, 2027-01-01): for speech the level, for transcription enough for about 4 minutes. `overhead_gb: 12.5` and `7` give 12.9 and 8.2 GB. With them, five sounds of 1,000 to 4,096 characters at normal speed and eight recordings of 4 minutes stayed within what was reserved.

Not tried: a client that leaves, other models, and recordings of more than 10 minutes.

### CrispASR

Built on 2026-12-31 (issue 212) as the first engine for audio alone, and the first for speech and transcription with GGUF models. The options and helper models are in [configuration.md](configuration.md), "The CrispASR support profile".

#### What CrispASR does

**Read** in the source of 0.8.61 (commit 1c8cfaa), or **seen** in a run of the released build on macOS on 2026-12-31, without Berth.

| Question | Answer | |
|---|---|---|
| Start | `crispasr --server -m <file>`. It listens once the model is loaded, and `GET /health` answers without a key | Seen |
| Key | `CRISPASR_API_KEYS`, for all but `/health` | Seen |
| Requests at once | One. `--server-workers` loads the model once more for each further transcription | Read |
| A client that leaves, transcription | It ends between two pieces of the recording. `GET /progress` has `busy` while it works | Read, `busy` seen |
| A client that leaves, speech | It goes on to the end, and `busy` stays false. The next request waited 11 s | Seen |
| A streamed answer | Speech as raw samples (`audio/pcm`). It stops when the client leaves. A transcript only on some models, else in one piece | Seen, the stop read |
| Downloads | A model for punctuation at the start, also without `--auto-download`, and others when a request asks for a feature. Once each, from fixed addresses, without a checksum. It never updates them or itself | The first seen, the rest read |
| Output | Kokoro prints the sounds of the text unless `--no-prints`. The name of a client's file is always printed | Seen, the way to stop it read |
| Files a request can name | `voice`: it refuses `..`, a leading `/` or `~` and `\\`, and finds a bare name in `--voice-dir`. A name with a `/` or with an ending such as `.wav` is taken for a path from the folder it runs in, and on Windows one with a drive is too. `lid_model` and `diarize_embedder` can be paths, which it tries to read as a model | Read |
| The codec | `--codec-model <path>` comes before its own search beside the model and in the cache folder. Without one Qwen3-TTS ends at the start. Orpheus, Zonos and Chatterbox start, and each request fails | Read |
| The voice folder | `--voice-dir`. `/v1/voices` lists every `.wav` and `.gguf` in it. A copied voice, by a recording or by a pack made of one, needs `consent_attestation`, else `400`. It can also store and delete recordings there, by `/v1/voices`, which Berth does not pass on | Read |
| Version | Its server does not say | Read |

| Question | Choice | Why |
|---|---|---|
| Tasks | Both on one engine, fixed | The command line is the same, and the model decides. On `mlx-serve` they are apart because an engine there also has chat |
| Downloads of helper models | Left to CrispASR, into a folder below `data_dir`. Not chosen: blocking them, with a proxy address where nothing listens, and having the owner put the files there | They are a few small files from fixed addresses, fetched once, and a request can only ask for the feature. Blocked, Berth would have to keep a list of them that changes with the engine, and a feature would be missing without a word. A program that is trusted to run is trusted with these |
| Downloads of whole models | Not allowed: no `--auto-download` | Berth serves the files it was given. That is the catalog's work |
| Punctuation for speech | Off | It would only load a model that does nothing there |
| Voices (issue 228) | One folder for all, `voices` in `data_dir`, made by Berth and open to its account only. Not chosen any more: the folder of the model | There the model itself counted as a voice, and recordings of people would lie among the catalog's files. The catalog holds none (owner, 2027-01-01) |
| The name of a voice in a request | Berth reads it, for CrispASR only, and refuses what could lead out of the folder, links included. Nothing of it is logged | The engine's own check lets some paths through, and looks at no link |
| The codec (issue 228) | The role `codec`, for `crispasr` only, or `files.codec` of a registered model | It can be in another folder, is counted and is protected while loaded, as a projector is |
| A codec that is missing | Said before the load for Qwen3-TTS, Orpheus, Zonos and Chatterbox, by the option `backend`, else by the names of file and alias. Nothing for others | Without it some look healthy and fail on each request. Berth opens no model file, and CrispASR goes by names too when the file does not say what it is |
| A client that leaves | Speech: the place is free when the answer is complete, as for embeddings on `mlx-serve`. Transcription: when `/progress` says so | Nothing else tells |
| The watermark | On. `no-watermark` turns it off, and Berth then also gives `--accept-marking-responsibility` | The operator decides, and the help and the documents say what that means |

#### With real engines behind Berth

On 2026-12-31, on macOS with Apple silicon: a Berth of this commit with CrispASR 0.8.61 and an oMLX 0.8.9 of its own, both on the loopback address. One short sentence, but for the long text.

| | CrispASR | oMLX |
|---|---|---|
| Speech, first request with the load | Kokoro 5.6 s (with the download of its dictionary), Supertonic 3.8 s | Kokoro 4.6 s |
| Speech after that | Kokoro 1.0 s, Supertonic 0.3 s | Kokoro 0.1 s |
| A long text with `stream: true` | First sound after 0.3 s, all after 9.2 s | After 0.2 s, all after 2.3 s |
| Transcription with Parakeet, after the load | 0.05 s | 0.04 s |
| Formats of the transcript | `json`, `verbose_json`, `text` and `srt` as asked | JSON whatever is asked for, and a real stream |
| M4A | Yes | Only with `ffmpeg` in the `PATH` of oMLX, else `500` |
| A client that leaves during a long speech | The place was free after 8.6 s | After 2.0 s |
| Memory, against the estimate with `overhead_gb: 1` | Kokoro 0.65 of 1.17 GB, Supertonic 0.46 of 1.24 GB, Parakeet 0.89 of 1.81 GB. Short sounds only | Not measured |

The recordings of CrispASR's temporary folder were gone after the requests, and neither the text nor the key was in Berth's log. `no-watermark` worked: CrispASR's own detector gave 0.57 for its WAV and 0.96 for the marked ones.

On 2027-01-01, a Berth with issue 228 and the same CrispASR on the same host: Supertonic spoke with the voice folder in place, with and without a voice, and names with a path were refused. **No model with a codec has spoken yet.** The one that was there, a Qwen3-TTS talker of 0.6B from `Serveurperso/Qwen3-TTS-GGUF` with its codec in another folder, does not load: CrispASR ended with exit code 1 after "required tensor missing: talker.token_embd.weight", before it came to the codec. Berth says so as the reason.

### The converter for videos

Built on 2026-12-29 for Open WebUI, which knows only OpenAI's `/v1/videos`. What it does is in [videos.md](videos.md).

| Question | Choice | Why |
|---|---|---|
| Where it is | A program of its own in Berth's package, `berth videos`, off unless somebody starts it. Not chosen: in `berth serve`, on or off by default | Berth stores no answers and needs no `ffmpeg`, and both stay so. A fault or a long piece of work in it stops no request to Berth. In the package it has the same version and tests |
| | Not chosen: a plugin system | One use is too little to find the right interface, and code of others would run inside Berth, beside its keys |
| Its base | The jobs, queue and reading of requests of [ltx-serve](https://github.com/meirongdev/mlx-learning) (MIT). Its notice is in `video_jobs.py` | It has this API in front of LTX already. It starts another engine itself, and refuses a first picture, so that part is new |
| Keys | The client's inference key goes on to Berth. Not chosen: a key of its own for each side | Berth counts for the right client, and there is one place to add and remove keys |
| The answer | Streamed, decoded as it comes and given to `ffmpeg` | It is up to 1.1 GB. With 297 pictures of 1280x704 from a fake engine the converter had 63 MB in memory and still answered other requests in 2 ms (Windows) |
| Encoding | Pictures first, then the sound is added without encoding them again | The engine sends the sound after the last picture |
| Jobs | In memory. Not chosen: a database | A job lives for minutes, and an unfinished one cannot be continued: the engine keeps nothing |

## What Splash does

Tried by hand on 2026-12-27, without Berth (issue 113): Splash 1.9.2 from its Homebrew tap on macOS 27.2.1, an M5 Max with 128 GB, on loopback, with a `HOME` of its own and `--max-cache-disk 0`. The model was Qwen4-35B-A3B, as a GGUF (`UD-Q4_K_M`, `unsloth`) and as MLX 4-bit (`mlx-community`), each with `incoai/Qwen4-35B-A3B-DFlash2`. **Seen** unless marked **read** (in its documentation or source).

### Which models and drafts it runs

**Splash is not a general engine.** It runs only the model families it has code for, and every model decodes with a DFlash2 draft. In 1.9.2:

| Family | Draft that its installer takes | Context limit, tokens | Pictures |
|---|---|---|---|
| Qwen3.8-27B | `incoai/Qwen3.8-27B-DFlash2` | 1,010,000 (262,144 native) | yes |
| Qwen3.6-35B-A3B | `incoai/Qwen3.6-35B-A3B-DFlash2` | 1,010,000 (262,144 native) | yes |
| Qwen3.5-122B-A10B, and its fine-tune Ornith-1.5-122B | `incoai/Ornith-1.5-122B-DFlash2` | 1,010,000 (262,144 native) | yes |
| Qwen3.8-Flash-Next | `incoai/Qwen3.8-Flash-Next-DFlash2` | 1,010,000 (262,144 native) | yes |
| Qwen4-35B-A3B | `incoai/Qwen4-35B-A3B-DFlash2`; an older `RadixArk/Qwen4-35B-A3B-Dflash2` stands in | 1,048,576 | yes |
| Flint | `incoai/Flint-DFlash2` | 262,144 | no |
| Inkling-2-Mini | `incoai/Inkling-2-Mini-DFlash2` | 1,010,000 | yes |
| Muse-Glimmer-1.5-30B | `meta-models/Muse-Glimmer-1.5-30B-assistant` | 1,048,576 | yes, and video |

The families and limits are what `splash families` prints in 1.9.2; the drafts and the pictures are **read**. **1.9.3 adds Mistral 5 Nano** (family `NemoChonk-Nano-95B-A7B`, draft `tlwu/NemoChonk-Nano-95B-A7B-DFlash2`, 1,048,576 tokens, text and pictures, GGUF and MLX), **read** in its source on 2026-12-28.

- **One draft per family**, trained for it. It is not made per file or quantisation: the GGUF and the MLX build took the same one. A fine-tune of a family is that family (**read**).
- **A draft is refused when it is not a DFlash2 checkpoint of the family**, in under a second: a Gemma 4 assistant draft ("draft is not a DFlash2 model"), and a third party's 8-bit MLX copy of the Qwen4 draft ("only Muse Glimmer's fractional_q4 draft loads quantized weights"). So a smaller copy of a draft is no draft.
- **Drafting cannot be turned off.** There is no option for it (**read**).
- **A model of another kind is refused**, before any weight is read, with the list of families: Gemma 4, gpt-oss, a Qwen3 embedding model and an OCR model, MLX and GGUF. Chat only; it has no embeddings, rerank or image generation.
- **Weight formats** (**read**): GGUF quantisations, MLX, and some others (AWQ, GPTQ, AutoRound, FP8, MXFP, NVFP4, 16-bit). Only the two above were run.

Only Qwen4-35B-A3B was run. A Splash engine in Berth has to say all this where an operator chooses it: in its support profile, in the reason a model is unavailable and in [configuration.md](configuration.md).

### Starting

`splash serve --model <owner>/<name> --model-dir <GGUF file or MLX folder> --draft-model <folder> --offline --host 127.0.0.1 --port <port>` starts both builds.

| Question | Seen |
|---|---|
| Until `GET /ready` is `200` | First start with a new `HOME`: 17 to 27 s. Later starts: 3 to 3.5 s. Until then the port is closed |
| Processes | A server (Python) and one engine under it |
| `--model` | Has to have the form `owner/name`. `--served-model-name` adds any other name. Answers name the `--model` one; an unknown name gets `404`, and a request without a name is served |
| `--model-dir` | Any part of a split GGUF does |
| No `--draft-model` | With `--offline` and nothing in the Hugging Face cache of its `HOME`: ends with code 1, naming the download. With the family's draft in that cache: takes it by itself |
| A draft folder that is missing, empty or wrong | Ends with code 1 or 2 and one line that says why |
| A model it cannot run, a missing path | Ends with code 1 and `no supported model has this architecture`, or what is wrong with the path |
| A taken port, a bad option or value | Ends with code 1 (port) or 2 |

**The messages hold full paths** of the model and the draft, so Berth has to make its own reason from them.

### Context and memory

| Start, GGUF | Context in force | What else happens |
|---|---|---|
| No `--max-memory` | 1,048,576 | Plans with 113.7 GiB of 128 |
| `--max-memory 48G`, with no `--max-context` or `100K`, `1M`, `1048576` | as asked | A prompt over it gets `400` `context_length_exceeded` |
| `28G` | 434,161 | Starts, with less context |
| `24G`, `20G`, `12G`, `8G` | 65,521 | **Starts.** Experts of the model stream from the SSD: 80 %, 62 %, 26 %, 8 % of them stay in memory |
| `28G --max-context 1048576` | 1,048,576 | Starts, and streams experts to make room |
| `12G` or `8G` with `--max-context` of 1M | none | Ends with code 1: `--max-context … exceeds the … tokens the model and --max-memory allow` |
| `4G` | none | Ends with code 1, with the bytes it needs |
| `--max-context 2M` | none | Refused as a value: at most 1048576 |

- **A tight `--max-memory` does not stop the start.** The answers get slower and the context shorter instead. The signs are `maximum_context_tokens`, `memory_plan.budget.context_bounds.bound` = `memory`, and `streamed_experts` not `null` in `/status`, and `context_length` in `/v1/models`. MLX behaved alike, with 647,153 tokens at `28G`. This changes what issue 111 takes for "more than the memory holds".
- **The context is per request.** `--max-concurrent-requests` is the most at once, not a promise: with a tight cap further requests wait for memory.
- The files were 33.5 GiB (GGUF) and 30.7 GiB (MLX), of which an 11 GB table stays on the SSD in both.

| Footprint, server and engine, `--max-memory 48G` | GGUF | MLX |
|---|---|---|
| Ready | 24 GB | 21 GB |
| After one prompt of 120,000 tokens | 25 GB | 23 GB |
| After four at once | 30 GB | 28 GB |
| After one of 600,000 | 36 GB | 34 GB |

- The footprint grows with what was asked and stays, up to the cap. The server is 0.4 to 0.65 GB of it, outside `--max-memory`, and the engine stayed within 1 GB of the bytes `/status` reports as allocated. An `overhead_gb` of 2 covers both.
- The vision projector of the GGUF is `--mmproj`, and with it a picture was answered; without it the GGUF serves text only. MLX has its own and needs none.

### Requests, stopping and restart

- **Running requests:** `/status` `active_requests` lists each with `phase` (`prefill`, `decode`, `waiting_resources`), also while a prompt is read. `admission.waiting` counts those that wait.
- **Queue:** `--queue-size` is the requests taken at once, running or waiting. One more gets `503` `frontend_overloaded`.
- **A client that leaves:** its request was gone within 0.25 s, streamed or not, while the prompt was read or during the answer.
- **`SIGTERM`:** ends in 0.1 s when idle. With requests running it gives them 5 s (`--shutdown-timeout`, at most 15), then ends them with `503` `server_shutdown`: 5.6 s at most seen. New requests get `503` at once, `/ready` says `503`. A second `SIGTERM` ends it in 0.7 s. Exit code 0.
- **`SIGKILL` of the server:** its engine was gone within 0.12 s. Nothing was left.
- **`SIGKILL` of the engine:** the server stays, `/ready` says `503` and **`/health` still says `200` `ok`**, and a new engine is ready after under 2 s. The running request gets `503` `runtime_unavailable`. `/status` counts it in `transport.restarts`.
- **Six failures in a row:** it waits 5, 10, 20 and 40 s between the later restarts, then ends with code 69.
- **`SPLASH_APP_PID=<pid>`** in the environment: Splash stops itself, as on `SIGTERM`, when that process ends: 0.1 s idle, 5.2 s during an answer. Berth can give its own, so a killed Berth leaves no Splash.
- **`--idle-release`** (tried with 5 s): the weights go, `/ready` stays `200`, and the next request takes 2.8 s more.

### Output, files and key

- **Output** has times, request numbers and token counts, a short hash of a request's tools, and the `Origin` of a refused browser request. No text of a prompt or answer was in it, also after errors and after a killed engine, and none was in `/status`, `/metrics` or a file under its `HOME` or `TMPDIR`. Error answers do repeat words of the request.
- **Files:** `~/Library/Application Support/Splash`, found through `HOME`, holds locks, a key file (`thinking.key`), what it read of the model and links to the model's files: 20 MB at most here. The model files were only linked. Outside `HOME` it used macOS's Metal shader cache of the account. The home folder of the account and its Splash folder and Hub cache were unchanged.
- **SSD cache:** on by default, up to 32 GiB, in files under `TMPDIR` that are deleted while open, so no listing shows them. Two prompts of about 24,000 tokens wrote nothing. `--max-cache-disk 0` turns it off; `--persistent-cache` is then refused.
- **Key:** `SPLASH_API_KEY`. Without the key, or with a wrong one, every route but `/health`, `/ready`, `/` and the chat page's files answered `401`. Without `SPLASH_API_KEY` all are open, also `/v1/memory/release`. The key was in no argument. `--no-webui` turns the chat page off (**read**).

### Options of 1.9.2

1.9.3 has the same option names and choices (**read** in its source, `server/serve_options.py`, on 2026-12-28). Its persistent cache is now encrypted, and it refuses a `--queue-size` above 3000, which Berth does not give.

From `splash serve --help`; the values were **read** there, not tried unless named above. A size is bytes or with `K`, `M`, `G`; a time is seconds or with `s`, `m`, `h`.

**Set by Berth, and not to be set by an operator:** `--model`, `--model-dir`, `--draft-model`, `--mmproj`, `--offline`, `--host`, `--port`, `--api-key` (the key goes in the environment), `--served-model-name`, `--announce-served-name`, `--max-memory`, `--idle-release off`, `--max-cache-disk`, `--max-cache-disk-writes`, `--persistent-cache`, `--cache-dir` (from the settings `prompt_cache…`, "Splash behind Berth"), `--no-webui`.

**An operator may want these:**

| Option | Values | Default |
|---|---|---|
| `--max-context` (`context_length`) | `auto`, or tokens up to the family's limit | `auto` |
| `--max-concurrent-requests` (`parallel`) | 1 to 64 | 4 |
| `--queue-size` | at least the parallel requests | twice them, at least 32 |
| `--language-only` | a flag: no pictures, less memory | off |
| `--kv-format` | `int8`, `bf16`, `nvfp4` (Qwen4 only), `q4_gs32_zpf16` (Muse Glimmer only) | `int8` |
| `--state-format` | `fp32`, `bf16` | `fp32` |
| `--cached-states` | `int8`, `exact` | `int8` |
| `--weights` | `original`, `auto` | `original` |
| `--activations` | `auto`, `bf16` | `auto` (`bf16` for Inkling-2) |
| `--expert-memory` | `auto`, `off`, a size | `auto` |
| `--expert-file-cache` | `off`, `on` | `off` |
| `--ple-memory` | `auto`, `off`, a size | `auto` |
| `--ple-file-cache` | `on`, `off`, `auto` | `auto` |
| `--sparse-kv-memory` | `auto`, a size | `auto` |
| `--verify-rows` | `auto`, `all` | `auto` |
| `--decode-share` | a number from 0 | 0.5 |
| `--decode-gap` | 1 to 30000 ms | 500 |
| `--gpu-share` | 50 to 100 | 100 |
| `--disable-ane` | a flag | off |
| `--reasoning-effort`, `--default-reasoning-effort` | `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` | the request's, the model's (`high` for Qwen4) |
| `--thinking-token-budget` | tokens | none |
| `--strict-thinking` | `auto`, `on`, `off` | `off` |
| `--sampling-default` | `name=value`, repeatable | the family's |
| `--request-timeout` | a time | none |
| `--shutdown-timeout` | 0 or `off`, up to 15 s | 5 s |
| `--max-request-size` | a size | 128 MiB |
| `--max-image-pixels` | 65536 to 4194304 | 4194304 |

**Left out to begin with:** `--revision` and `--draft-revision` (not with local files), `--lora`, `--loop-adapter`, `--chat-template-file` and `--thinking-end-text` (files or free text), `--allowed-host`, `--allowed-origin`, `--cache-history-spacing`, `--recalibrate-ane`, `--allow-idle-sleep`.

### Not tried

The seven other families, pictures in a request, LoRA, two Splash processes at once, a start by launchd with nobody signed in, and 1.9.1 against 1.9.2.

## What Basalt does

[Basalt](https://github.com/goodmai/basalt) is the second one-model engine for MLX models (issue 89). What a real 0.25.0 does behind Berth is in "The support profiles with real engines" (issue 104). Its support profile and command line are in [configuration.md](configuration.md), "The Basalt support profile". Basalt releases every few days. These were **read** in the source of 0.25.0 (commit db4d596, a tag without a GitHub release yet; 0.24.0 was the latest release) on 2026-12-27, or **seen** on an Apple silicon Mac with 0.24.0 without Berth on 2026-12-23 and 2026-12-24.

| Question | Answer | |
|---|---|---|
| Start | `basalt serve --model-path <folder> --host 127.0.0.1 --port <port> --rest`. `--rest` leaves out MCP on stdin | Seen, `--rest` read |
| Model name | With `--model-path` alone it knows the model by the folder's path, and another name got `400`. With `--pin-model` every request is served by the loaded model, whatever it names, and none loads or switches one | `400` seen, the pin read |
| Health | `GET /v1/health/ready`: `503` while it loads, then `200`, without a key | `200` seen, `503` read |
| A model that does not load | It can go on without one ("stub mode"), says so in a line on stderr that ends in "running in stub mode.", and is then never ready. Its health answer is the same as while it loads | Read |
| Running requests | `activeRequests` in `GET /api/v1/stats` | Field seen, not tried with a request running |
| Version | `version` in `GET /api/v1/health` | Read |
| Home folder | It ignores `HOME` and asks macOS for the account's home. `CFFIXED_USER_HOME` moves it | Seen |
| | Below it: `.basalt/config.json`, the session log, `logs/app.log`, model checks, and the Hugging Face cache | Read, partly seen |
| Config file | `config.json` can also name a server for the cloud fallback and more keys. `--no-default-config` leaves it unread | Read |
| Session log | The default, `full`, stores prompts and replies. `meta` keeps counts and hashes, `off` nothing | `meta` seen, the rest read |
| Prompt cache | In memory, by default half of what the GPU limit leaves after the model: 51 GB beside a 15 GB model on a 128 GB Mac. `--prompt-cache-mb` limits it | Seen |
| Drafting | By default it loads a draft head it finds with the model, when it fits. `--no-mtp` stops that. Drafting from the prompt stays on | Read |
| Parallel requests | `--max-concurrent` (default 1), each with its own KV cache. `--max-queue` more wait (default 8), then `503` | Read |
| Context | No option for a context length. `--max-tokens` caps a reply. A prompt that leaves no room gets `413` | Read |
| A client that leaves | A streamed answer is cancelled. For one that is not streamed this was not found | Read |
| Key | None needed on loopback. With `BASALT_API_KEY`, everything but the health routes needs it, as a bearer token | Read |
| Headers | `403` for a `Host` that is not loopback and for an `Origin` that is not its own, `415` for a `POST` that is not JSON | Read |
| Pictures in a request | Only as `data:` URIs: it opens no file and fetches no URL that a request names | Read |

What Berth makes of it, decided by the owner on 2026-12-24 and with the support profile of 2026-12-27:

| Question | Choice | Why |
|---|---|---|
| What can be set | The support profile: `prompt-cache-mb`, `max-tokens` and `no-wired-limit`. Each of the engine's other options waits until it is added | An operator should not be able to open the engine or have it write prompts. Not chosen: a command template with a blocked list, which a new version slips past |
| Prompt cache | The engine has to limit it, and Berth counts the limit for each load | Otherwise one load can take half of the GPU's memory |
| Key | A random one for each engine instance, in the environment | The admin routes can download and load models |
| Context length | No setting | Berth does not show a limit that it cannot enforce |
| A model it cannot load | The load fails as soon as Basalt's line about stub mode is read, with fixed words of Berth's. `start_timeout_s` stays for a Basalt that words it differently (issue 172) | The health answer does not tell, and the rest of the line can hold a path. Not chosen: checking the model folder before Basalt starts |
| `parallel` | A load setting, passed as `--max-concurrent` | Basalt has room for so many. It can still answer `503` at once, by its source: it reserves memory for each request by its prompt and `max_tokens`, and refuses under memory pressure or heat. A lower `max-tokens` makes `parallel` above 1 more usable |
| `/v1/completions` | Refused with `400` before a load | Basalt does not have it, so a client would wait for the load and then get `404` |
| `Origin` | Not passed on to this engine. The other engines still get it | Basalt refuses a browser's |

## The support profiles with real engines

Run on 2026-12-28 behind Berth on the inference host (macOS 27.2.1, an M5 Max with 128 GB), with a Berth of its own on loopback, built from `main` at 67da8e5: `llama-server` 1.2.0 (build 13368, `7b923e60a`), `mlx-serve` 26.12.6, oMLX 0.8.9, Splash 1.9.2 and Basalt 0.25.0. **For each engine: every option of its support profile was given to it** (all together and, where an option has choices, each choice), and an unknown option, a refused one and a wrong value were refused. The models were small ones, but Qwen4-35B-A3B for Splash. **The build was from before Splash's prompt cache (issue 170): Splash kept none on disk**, so the run says nothing about that cache.

| Engine | Options | What did not load, or had no effect |
|---|---|---|
| `llama-server` | All 49 load together, and every choice but one | `split-mode: row`: "device MTL0 does not support split buffers". Metal cannot |
| `mlx-serve` | All 13, also for embeddings and images | Nothing. `cache-ram` of `llama-server` was added to the size of its load |
| oMLX | 32 load settings one at a time, 19 request settings alone and together | Nine load settings that the model or the engine did not take, each refused by oMLX with a reason. A load without them put every setting back |
| Splash | All 16, with a GGUF model | `kv-format: q4_gs32_zpf16` is for Muse Glimmer only. Berth's reason now says that the family does not take the format |
| Basalt | All 3 | Nothing |

A `reasoning-parser` of oMLX has to be one of the parsers of xgrammar, such as `qwen_3`: `qwen` was refused, though Berth's help named it.

**Making room** worked between `mlx-serve`, Splash and Basalt: an idle model on one was evicted for one on another, and a busy one finished its answer first. Pictures of FLUX.2 klein (4-bit) at 512x512 took 1.1 to 1.9 s and 8 GB, with `no-w8a8`, `w8a8` or neither.

### Splash 1.9.2 behind Berth

Qwen4-35B-A3B, GGUF and MLX, `parallel` 2.

| Question | Seen |
|---|---|
| Load | A cold load and first output after 3 s (GGUF) and 15 s (MLX) |
| Requests | Two at once ran at once. Eight long ones two at a time: none refused. Chat, completions, responses, pictures and a request with an `Origin` were answered |
| A client that leaves | The engine was idle within 0.2 s, streamed or not, also while the prompt was read |
| A prompt above the context | `400` `context_length_exceeded`, and the next request was answered |
| A wrong draft, a model of no family, `memory_gb: 4`, a context of 1,048,576 with `memory_gb: 10` | The load fails with a reason and no path, and no process is left |
| **`memory_gb: 24`, with files of 35 GB** | It loads and reads experts from the SSD: 22 GB footprint, about 490 (GGUF) and 210 (MLX) tokens a second in a short answer. The log says so |
| Unload | When idle, by hand, and after a running answer |
| Its engine or its server is killed | The running request gets `runtime_unavailable`, and requests are answered again after under 2 s. A killed server is loaded again by the next request |
| Berth is killed | Splash ended by itself within 1 s |
| Privacy | No key in an argument, loopback only, nothing changed in the account's home, and with no prompt cache no word of a prompt or answer in a file or log |

**The prompt cache on disk** (issue 170), run on 2026-12-29 with the same GGUF model and version, a context of 32,768 and prompts of about 12,000 tokens. Except where one row says otherwise, with the default, `persistent` and 32 GiB:

| Question | Seen |
|---|---|
| Time to the first token | 1.2 s cold, 0.02 s again on the loaded model, 0.05 s from disk after an unload and after a restart of Berth. 3.1 s after an idle unload, with the load itself in it. 12,000 of the 12,010 tokens came from the cache each time |
| Size | About 0.16 GB for each such prompt |
| **A small limit** | With `prompt_cache_gb: 0.2` nothing was left after an unload: Splash took 0.13 GB as its limit, less than one prompt needed. With 1, all of three prompts were kept |
| The folder | Folders 0700, files 0600, and left out of Time Machine |
| What is in it | No word of the prompt as plain text. What it has can still be turned back into text (read) |
| Outside it | No word of a prompt in any other file, and nothing left in `TMPDIR`. Token ids were not looked for there |
| `session` | Two deleted files below `TMPDIR` while it runs, nothing written to the kept cache, and the prompt was read again after an unload |
| `off` | No file. The loaded model still answered the same prompt from memory |
| Stopping | An unload took 0.3 s. A stop of Berth during an answer took 7.5 s: the answer came to its end, and no kill was needed |
| Two instances of one model | The second waited 20 s for the folder, then loaded and answered. State and the log say that it does not keep its cache |

### Basalt 0.25.0 behind Berth

Gemma 4 E2B, `parallel` 2, `prompt-cache-mb` 2048.

| Question | Seen |
|---|---|
| Start and load | It starts with Berth's arguments, `CFFIXED_USER_HOME` moves its home, and first output came after 1.6 s |
| Requests | Two at once ran at once. Eight long ones two at a time, `max_tokens` 4000: no `503`. **How often it answers `503` under memory pressure or with long prompts is still open** |
| A client that leaves | A streamed answer stopped within 0.1 s, and within 4 s while the prompt was read. **One that is not streamed is generated to its end** (25 s). Berth keeps its place until Basalt counts it no more, as for `llama-server` |
| **A very long prompt** | **504,516 tokens were answered, not refused with `413`**, in 160 s, with a footprint of 18.3 GB at the most where 10.4 GB were reserved, and 4.8 GB after it (issue 171) |
| A folder that is no model for it | An image model leaves it in stub mode, and the load failed after `start_timeout_s`. Berth now fails it when Basalt says so (issue 172): seen on 2026-12-31 with 0.24.0, after 0.5 s and with no process left. An embedding model that is a causal language model loads and answers nonsense |
| Memory | Footprint 3.2 GB loaded, 4.8 GB after twelve prompts of 14,000 tokens, 5.9 GB after two of 54,000 at once. Reserved 10.4 GB. With `no-wired-limit` the same |
| Unload | When idle, by hand, and after a running answer |
| Berth is killed | **Basalt keeps running.** The next start of Berth ends it |
| Privacy | No key in an argument, loopback only, no word of a prompt or answer in a file or in its `app.log`, nothing made in the account's home |

## Engine instances

Built on 2026-12-22 (issue 5): `src/berth/launcher.py` and `src/berth/processes.py`, behind the interface in `src/berth/instance.py`.

- **More than one engine type** (issue 53). The launcher has what every one-model engine shares: ports, processes, the start timeout, stopping and the cleanup after a crash. What only one type knows is behind `Program` in the same file: its command line and environment, when it is ready, which requests it runs, whether it uses its draft and the context it gives. `src/berth/llama_server_program.py` is the one for `llama-server`, `src/berth/mlx_serve_program.py` the one for `mlx-serve`, `src/berth/basalt_program.py` the one for Basalt, which also gives each instance a key. The settings of each are a subclass of `OneModelEngine` in `src/berth/host_config.py`, which also says whether the parallel requests are a load setting, which tasks the type is used for and for which of them the engine works on unseen when a client has left. All one-model engines share one `instances.json` and the part of the budget that the pools leave.
- **Ready** means that health answers `200` and that the port belongs to the process Berth started, so another program's answer is never taken for the engine's.
- **With a draft**, the engine is started with `--model-draft` alone, so that it can recognise the kind of draft. If `GET /slots` then says that it does not draft, it is stopped and started once more with `--spec-type draft-simple`, for an ordinary model. Berth remembers that for the draft until it stops. If the engine does not draft then either, the load fails: never a plain load instead. Berth opens no model file, so it cannot know the kind beforehand. Each of the two starts has the whole start timeout.
- **A failed start or an unexpected exit** gives a reason that may be shown to a client. What the engine printed until then goes to Berth's log, with the folders of the program, the model files and Berth's data left out. Once it is ready its output is read and thrown away, because it can quote requests.
- **Stopping** asks first (`SIGTERM`) and kills after 10 s, on macOS after 60 s or when the time of a stop of Berth is over, for the whole process group. Windows has no request that `llama-server` answers, so there the process and those it started are ended at once.
- **Why 60 s on macOS** (issue 187): in oMLX's [issue 2184](https://github.com/jundot/omlx/issues/2184) the memory of a killed process with a very large model stayed wired until the Mac was restarted, and a clean unload took 6.7 to 10 s. oMLX gives Splash 60 s. That was read. On 2026-12-31 Berth killed two frozen engines on macOS 27.2.1 after the 60 s, a `llama-server` with 2 GB reserved and an `mlx-serve` with 22 GB, and all memory came back. Nothing larger was killed. The time is one number: one that grows with the size of the load would need measurements that nobody has. An engine that ends sooner costs nothing, and one that hangs keeps its room for up to a minute. The time counts once for a process, however often it is asked to stop.
- **launchd gives Berth 60 s at most** ([Apple's support confirms it](https://developer.apple.com/forums/thread/854315), since macOS 26.4), so there the whole stop has one deadline, 50 s from when Berth was asked (issue 221, `src/berth/stopping.py`). Before, the times added up to more than 100 s, and with an engine that hung during an answer launchd ended Berth first and the engine ran on (2026-12-31). Running answers get 15 s (owner, 2027-01-01). An engine that still runs 49 s after the request is killed, so it has at least about 30 s, which a Splash with a persistent prompt cache needs, and more when the answers end sooner. Whatever waits for an engine reads the deadline as it waits, so an unload that was under way, a start that is given up and the unloading of models in an oMLX are held to it too. All engines are stopped at once. One that is still there a second after the kill is left to the next start. Being asked a second time skips the wait for answers and changes nothing else. **Seen on 2027-01-01** on macOS 27.2.1, as a launchd job of a user with `llama-server` and a 0.8 GB model: with a frozen engine, idle or during an answer, and with two of them, Berth ended by itself after 49 to 50 s and left no process. Not tried there: a Splash, and a larger model. Linux and Windows keep the single times, because a service manager can be told to allow their sum.
- **What an earlier Berth left** gets 10 s at the start and is then killed: Berth answers nobody until then, and such an engine has mostly been asked before. Whether its memory comes back is looked for while Berth already answers. A one-model engine is started only after that look, for up to 10 s, because what it takes would count as missing. A load in an oMLX does not wait for it. With a frozen `llama-server` left by a killed Berth, launchd started the next one and it answered 12 s after the kill (2027-01-01).
- **Memory that does not come back after a kill** is looked for on macOS: free memory just before the kill, plus the footprint of the engine, against free memory for up to 10 s after it. The footprint leaves out the pages of a mapped model file, which macOS may not count as free although nothing is lost ("Free memory"). It is reported when more than half, and more than 1 GB, is missing. The load counts as in memory until then, so no other one starts and blurs the number. While Berth stops, the look is left out: it would take time, and nobody could read the result. It is a sign and no proof, so it changes no decision: another program may have taken the memory. It is not kept when Berth starts again. An engine that ended by itself, or was killed by somebody else, is not looked at.
- **After a crash**, `instances.json` in the data folder says which processes were Berth's, by process ID and start time together. At start Berth stops those and no others. Berth holds a lock on `instances.lock` beside it for as long as it runs, so a second Berth on the same data folder does not start. A crash in the moment between starting a process and writing the file leaves a process Berth will not stop.
- **Under systemd** the example service has `KillMode=mixed` (issue 50): systemd asks only Berth to stop, and kills whatever is left in the service once Berth has ended, also in a crash. A killed engine loses nothing that its next start needs. That also covers the process of the line above. Not chosen: `process`, which leaves the cleanup to Berth. The engines then keep their memory until Berth has started again, or for good when it cannot. Nor the default, `control-group`, which stops the engines while they still answer. launchd and Windows leave the engines running after a crash, so Berth's own cleanup is needed there.
- **`psutil`** finds a process's start time, children and ports. The alternative was separate code for each system.

## Considered and not chosen

- **Build this into the catalog's host agent.** The agent does long file jobs and is updated often; the request path should be neither. A catalog outage would then also be an inference outage.
- **Keep llama-swap and add an agent in front of self-loading engines.** Two things would decide what is in memory, with no shared budget, and a config reload unloads running models.
- **Let the catalog start engines.** Start, health and eviction belong to the same component as the hold, or a request waits on a round trip to another service.
- **Let the catalog own workloads** (decided on 2026-12-19, reversed on 2026-12-21). It does not know the host's engines, allowed settings or memory, so it would edit settings only Berth can check; workloads could not change while it is down; and a standalone Berth needs an editor anyway. What the catalog needs is to know which artifacts workloads use, and state tells it.
- **Let the owner of workloads depend on the mode**, or keep both sides in sync. Two editors, or two copies that can disagree.
- **Merge Berth into the catalog.** One install and one database, but inference would stop with the catalog's agent, and Berth could not be used alone.
- **A new central service for several hosts.** Another service to run and back up, for what one Berth's UI can do through the others' APIs.
- **A separate listener for the management API and UI**, on loopback or with TLS of its own. Chosen against on 2026-12-22: the service is internal and sits behind the internal reverse proxy.
- **Have the catalog mark models for personal use only.** Berth serves only on its own host and would do nothing with the mark. Keeping such models off cloud routes is the LLM gateway's job.
- **SQLite for workloads.** Safe concurrent writes, which one process does not need, against a file a person can read. The usage totals are another matter: "Usage totals".
- **Go.** A single binary and simpler process handling, against a second toolchain.

## Workloads, the management API and the UI

- **A workload** holds a name, an alias and, optionally, an engine and engine profile settings. What it leaves out comes from the model's defaults in Berth, then the host's.
- **Changing a workload** affects new requests only. Requests in flight or queued finish on the load they were given; the old load then goes idle and is unloaded like any other.
- **Saving** is refused with the reason when the alias is unknown, the engine is missing or cannot serve the format, a setting is out of range, or the load can never fit in what the resident models leave. A workload that is imported, or that stops working later, is kept and shown as unavailable with the reason.
- **A name** that is both a workload and an alias means the workload. Berth refuses to create a workload with the name of an alias it knows.
- **Stored on the host** in Berth's data folder, which is the only record of workloads and needs a backup.

Rules that keep a hosts view cheap to add later:

1. The UI uses only the management API. There are no private routes.
2. Every Berth reports its host name and API version.
3. Workloads, model defaults and registered models can be exported and imported. This is also the backup.
4. Every edit carries the version it was based on. A stale edit is refused and shown the newer version.

**What the UI does**: shows loads, memory, requests in flight and rejected names with reasons; unloads or reloads a model; registers models (local source); edits workloads and model defaults. **What it does not do**: downloads, chat, logs ("The last events" says why those are none), charts, or anything in the host config but the settings that Berth keeps itself ("Settings that Berth keeps"). Engine commands and the paths of programs are never shown or edited there. The address of an oMLX is, since the engines are edited there: "Engines that Berth keeps". Keys are set and removed there and never shown, and the paths of key files are not either. The catalog's address and the one for its calls are, since 2026-12-28: they are loopback addresses, and the owner wants every setting in the UI (issue 145).

**Security**: the management API and UI need the admin key, or in the browser a sign-in with OpenID Connect. The browser session that signing in creates is protected against cross-site requests. The UI can be turned off in the settings.

**Files, with the local source**: Berth lists folder and file names and reads file sizes, inside the model folders in the host config and nowhere else, following no link out of them. It never opens a model file or changes one.

### How the management API works

Built on 2026-12-22 (issue 16). `src/berth/management.py` has the endpoints, `src/berth/entries.py` the edits, and `src/berth/sessions.py` signing in and the cross-site check. Every endpoint and error is in [http-api.md](http-api.md). An **entry** is one registered model, model default or workload.

| Question | Choice | Why |
|---|---|---|
| What a version is | A digest of all entries together | It means the same after a restart, when a counter would begin again. One entry can make another unavailable, so an edit is based on all of them |
| Where it goes | `?version=` in the address | A reverse proxy may change an `ETag`, and a `DELETE` has no body |
| An edit that makes other names unavailable | Refused at first, with the names and reasons, and accepted when sent again with `confirm=true`. This covers a resident mark, deleting a model that workloads use, and any other edit. A workload that would switch a model back and forth asks in the same way | Every client is told, not only the UI, and with the version the answer cannot be about something older |
| Import | Replaces all entries, and asks first when that would remove or change any | It is also how a backup is restored |
| An import that cannot be served | Kept, except when the resident models do not fit together: that is refused | Berth could not start with it |
| A model file that goes missing while Berth runs | Shown with the reason, and the name is not withdrawn: Berth keeps the size it saw. At a start there is no such size, and the name is rejected | Opening the UI, or editing another workload, must not stop a loaded model from answering because a disk is away for a moment |
| The only draft | When a workload or model default is saved or imported with drafting on, no draft named and one registered, that draft's name is written into it | A draft registered later must not change what a workload uses, or make it unavailable |
| Looking at the files again | When the entries are read and at each edit | A file put on disk later must not need a restart, and nothing has to run in the background |
| A client that leaves during an edit | The edit goes on | It must not stop between the file and what is served |
| How a client learns when a load is done, and how long it took | `POST loads` answers at once, and state has the phase and the times of each load (decided by the owner on 2026-12-24). Not chosen: `?wait=true`, which keeps a connection open through a load of many minutes, past the limits of a proxy; and a client that asks for state again and again and measures by itself, which is only as exact as it asks often | The times are right for every load, also one that nobody watched |
| Cancelling a load that nothing else needs | `200` with the load as it was last, and `202` when it goes on | The client sees which of the two happened without asking for state |
| `outdated`, for Reload | Compares the files of the load with those its alias has now. With the local source that is a model registered again with other files, or whose path goes through a link that has changed, once an edit makes Berth look; with the catalog, also another revision | One rule for both sources |
| Sessions | Random, kept in memory, tied to the admin key they began with | A key that is taken back ends them. After a restart the user signs in again |
| The cross-site check | `Origin` must be Berth's own address for every request with a session that changes something. The cookie is also `HttpOnly` and `SameSite=Strict` | Other services under the same domain count as the same site, so `SameSite` alone does not stop them |

**Not tried for real**: the warning about two workloads that switch one oMLX model, and the refusal when the other load is resident. They were seen in the UI and with requests, with a fake oMLX. The switch itself, and a reload for a newer catalog revision, ran with a real oMLX and ModelHarbor on 2026-12-25.

### How the web UI works

Built on 2026-12-22 (issue 16). `src/berth/web_ui.py` serves the files in `src/berth/ui/`.

| Question | Choice | Why |
|---|---|---|
| What it is made of | Plain HTML, CSS and JavaScript modules, with no framework and no build step | A few pages do not need one, and there is nothing to install, build or keep up to date |
| Where it is | At `/` on the client address, part of the Berth package | One service and one address. It works without internet access, fonts included |
| Who gets the files | Anyone who reaches the address | They hold nothing about the host. A key on them would mean a second way to sign in. OpenID Connect became one later, and it works with the session, so the files still need nothing |
| The admin key | Sent once, to sign in, and then forgotten. It is in no address, storage or log | The session's cookie cannot be read by a script |
| Names, reasons and paths | Always put in as text, and the content security policy forbids turning text into HTML | They may come from an imported file |
| Staying current | Asks for state every 2 seconds while the page is visible, and for the entries when their version has changed or after 30 seconds | Simple, and enough for one user. Reading the entries looks at the model files, so it is done less often |
| Drawing again | Only the parts of the page that look different. The focus goes back to the element with the same `id`, so every link and button on a page that refreshes itself needs one | State has the free memory of the host, which changes nearly every time. Drawn again each time, a page took the focus from links without an `id` within 2 s, and a screen reader would read out the one with the focus again |
| Only words differ in such a part | They are changed in place, and the part is not drawn again (issue 124). So the focus does not move at all, and nothing is read out again. What a button does may then depend on nothing but its `id`, because the old one stays | Numbers and times change much more often than which loads there are |
| Times on the State page | One that goes on is rounded to 10 seconds, and from a minute on to minutes. How long loading took is exact, because it stays. A failure has its date too when that is not today. A loaded model always has the line on its idle unload, also when it is busy or resident | Nobody needs the second, and the page stays calm. Without that line the rows below would jump each time a request comes or ends |
| Running requests | One line for each under its load, with all that state has of it (issue 125). Without a last output it says "No output yet, or not streamed" and gives no time. When its client has left, it says so instead, in amber. A loaded model without requests has a line too | A count without an end looks alarming, and for an answer that is not streamed it means nothing. With the line for none, the rows below move less |
| The Stop button | Beside each running request that somebody still waits for (issue 126). Its name for a screen reader has the request's ID and name. The page asks first, because the client loses its answer. With the request gone, or without its button, the focus goes to the heading of its load. The page is drawn again behind the question, so the button that asked may be another by the end: the focus then goes to the one with the same `id`. When it cannot be stopped any more, the page says why, in view like the messages about a load | Nothing brings a cut answer back. Requests often end by themselves while the question is open, and a message out of view looks like nothing happened |
| Recent events | At the end of the State page, newest first (issue 127). Every line has the same elements, also without a count. Nothing there takes the focus, and it is no live region | A new line then moves nothing but the lines below it. Once the list is full, only words change. A screen reader is not interrupted |
| The search on the Workloads and Models pages | Its fields stay the same elements while the page is drawn again, and so does the line with the number of results. The browser does the search, on what the page has anyway. Each page has its own. It is kept in the page only, until the user signs out or loads it anew. A name that cannot be served has no task and no engine, so a filter hides it. The model defaults without a model are searched and counted too (issue 128) | A new search box would lose the cursor every time a load changes. A screen reader tells of a new text only in an element that stays |
| The Copy button | The browser's clipboard, and where a page has none, as over plain HTTP from another computer, the browser's older copy command. It says that it copied, or that the browser did not let it. Not chosen: no button there | The older command is out of date, but browsers still have it, and without it the user would have to type the name there |
| A form that is open | Never redrawn by itself, and kept when the session ends or Berth restarts: the sign-in question comes in front of it | What the user has typed must not be lost |
| A stale edit | Shows what changed in that entry, then saves over it or discards on the user's choice | Another entry may be all that changed |
| The Load button | Beside each workload and model that can be served and has no load. With a load, its phase is there instead, in the same place, so the focus stays on it after a click. The page does not wait for the end: it says that the load has begun, or why not, and offers the way to State. That message stays in view while the page is scrolled, because the lists are long and it is at the top. **Cancel load** is on State only, and only for a load that a command keeps going (issue 105) | A button that would do nothing misleads. State has what the load waits for and how it ended, and one place for that is enough |
| The Measure button (issue 131) | Beside Load, for each workload and model for chat that can be served, whether it is loaded or not. While the name is measured, "Measuring" is there instead, in the same place. While another one is measured, the button stays, and the page says why it does not work now | Load goes away once a model is loaded, and that is when measuring is of most use. A button that comes and goes on every line with each measurement would make the lists restless |
| The Measurements page (issue 131) | A page of its own: the one that runs with its Cancel button, the names without a result with the reason, and one table with the last result of each name. "Not known" stands for each value that is `null`. Where the window is too narrow for the columns, each name has a block of its own, with the same words. What the values mean and how exact they are is below the table | Two workloads can be compared only when they are side by side, and the State page is long already. The narrow form is still a table for a screen reader |
| A reservation of the host | A notice on State, with who has it and until when, and **End reservation**, which asks first | Ending it cannot be undone, and may spoil a test of hours |
| A name that is taken | The form for a new entry refuses it, except the one name the user has chosen to save over after a stale edit | The API would replace the entry, which is what it is asked |

Sessions belong to a host name, not to a port: two Berths opened under one host name sign each other out. There is one Berth per inference host, so this only shows up in tests.

## More than one inference host

Each host runs its own Berth with its own workloads, because the same workload name usually needs a different model, engine and settings on each machine. Clients use one name, and the LLM gateway chooses the host.

A **hosts view** could let one Berth's UI manage the others. It is not planned until there is a second inference host (owner, 2026-12-25). This is how it would work: it calls their management APIs with their admin keys. An edit goes straight to the Berth that owns it, so there is no shared database and no sync, and every host works when the others are down. Until then, use each host's UI, with export and import.

## Host config

See [configuration.md](configuration.md) and [config/berth.example.yml](../config/berth.example.yml). The host config is installed with the host, and edited neither in Berth's UI nor through the catalog: it holds the data folder, the file with the admin key, the programs that engines may be started with and the custom options file. All else in it is for the first start.

## Settings that Berth keeps

Issue 145 moves the settings of the host config into Berth, to be edited in the web UI, in parts. The first was built on 2026-12-28: the memory budget, the free memory to keep, the hold limit, the wait before draining and the log level, and the same day what the model list hides (issue 161). The second, also that day: the source of the models, the model folders, the default engines, and the catalog's address, poll time and `hooks_listen`. `src/berth/settings.py` has the file, `src/berth/entries.py` the edits. What each does is in [configuration.md](configuration.md), "Settings that Berth keeps". The third is the keys, in "Keys that Berth keeps" below, and the fourth the engines, in "Engines that Berth keeps". The fifth and last is how clients and browsers reach Berth, with the start of a new Berth, in "How Berth is reached, and a new Berth" below. **What stays in the host config**: the data folder, the file with the admin key, the programs and the custom options file.

The owner decided three things on 2026-12-28:

| Question | Choice | Not chosen |
|---|---|---|
| What an existing host config is for | Its settings are taken over once, and then only the stored ones count. Berth says when the host config still has another value | The host config wins over the stored ones, or both can be edited: then one setting has two places |
| A stored setting that cannot be used at a start | Berth starts and shows it. Only what depends on the setting is unavailable | The last good settings: Berth would run with others than the file says. A repair mode, with nothing but the UI: one wrong number would stop every model |
| When a change of the model source counts | After a restart. The new one is kept and shown beside the one in use | At once: every name, load and hook depends on it |

The rest follows from these, or from how entries work:

| Question | Choice | Why |
|---|---|---|
| Which file | `settings.json` in `data_dir`, beside `workloads.json` | An export of the entries stays what it was, and an older Berth ignores the new file |
| When they are taken over | At the first `berth serve`, once no other Berth can use the data folder. If the file cannot be written, Berth logs it and goes on with the host config | `berth check` changes nothing, and runs under other accounts |
| An edit | All settings together, with a version of their own | An edit of a workload does not make an open Settings page stale. One lock serves both, because each decides what the other may do |
| The settings and the names change in one step | `Loads.set_names` takes both | No request is judged by the new names and the old budget |
| A lower budget | Idle loads go, least recently used first and those kept loaded when possible last. Nothing is drained, and no resident load goes | It must not end or delay an answer. A busy load goes once it is idle |
| A budget that is too small for the pools, maxima or resident models | An edit is refused. At a start Berth shows it | An edit has somebody who can choose another number at once |
| A bad memory setting at a start | Nothing is loaded | There is no default for the budget, and a guess could take the memory that the host needs |
| Resident models that do not fit at a start | All of those are left out, and an edit may leave that so until they fit | Berth does not choose which of them matters less. Before there is a `settings.json`, this still stops the start |
| What `model_list.hide_without_workload` leaves (owner, 2026-12-28) | Workload names only. Not chosen: also the alias of a model that a workload uses | Clients then pick the stable name, and the workload can move to another model without them |
| A name that the list hides (owner, 2026-12-28) | Is served as before. Not chosen: `404`, as for an unknown name | Hiding is for a tidy list. Clients that use an alias would stop working when it is turned on |
| A file that lacks a group | It is taken over from the host config at the next start, as with no file | Each part of issue 145 adds groups, and a default for the model source would lose every name |
| A mistake in one of the `models` or `catalog` settings | The others of the group still count | They do not depend on each other, unlike the budget and the free memory |
| What an edit is checked against | The config as it is after a restart. When the source becomes the catalog, its token has to be there | Without it no name could be served after the restart |
| A new default engine, and a loaded model of the catalog | The name moves to the new engine at its next request | An engine that the catalog changes waits until the model is unloaded. This one the operator has just asked for |
| `hooks_listen` that is in use | At an edit it is refused, before anything is saved. At a start Berth goes on and tries again every 5 s. Until 2026-12-28 it did not start | No answer is safe for the files, and the models can answer. Trying again replaces the restart by the service manager |
| A new `catalog.url` while a question is open | Its answer is not used | It is from the old address, and its paths may not be the new catalog's |
| The last inventory | `inventory.json` in `data_dir`, and no setting. The file at the old path is read while there is none, and copied at the start | An update has to survive a catalog that is away. The old file is left where it is: Berth deletes nothing it was only given the path of |
| Export and import | A file and buttons of their own, on the Backup page. `settings.json` is the same file, and `berth settings` prints it | Settings belong to one host, and entries may be taken to another |

## How Berth is reached, and a new Berth

The last part of issue 145, built on 2026-12-28. `src/berth/client_side.py` has the listeners and the trial. What each setting does is in [configuration.md](configuration.md), "A change of how Berth is reached".

The owner decided two things on 2026-12-28:

| Question | Choice | Not chosen |
|---|---|---|
| What Berth still reads from the host | A small host config: `data_dir`, the admin key's file, `programs` and the custom options file. Two of these are enough to start | No file at all, with options on the command line: every service definition would need a change |
| A change that would lock everybody out | It counts at once, and is undone after 5 minutes unless somebody signs in with it | After a restart: the operator finds out only then, with nobody at the page |

The rest follows from these:

| Question | Choice | Why |
|---|---|---|
| What is in `settings.json` during the trial | The addresses from before, with the rest of the edit | A stop, a crash or a restart then goes back by itself |
| What shows that a change works | A sign-in that arrived at the new address, from a page that the new settings allow | It is the very thing that could be lost. A request with a key shows nothing of the browser's way |
| A page that is signed in already | A button there | Browsers send the cookie to every port of a host, so no sign-in is asked for at the new address |
| The web UI turned off | Goes on until the change is confirmed with the admin key | Nobody can sign in to show that it works |
| The new address includes the old one, on the same port | The old listener is closed first, and taken again if that fails | No system that was tried, Windows 11 and Linux, lets the same program listen at both. Connections that are open go on |
| The old address is gone when Berth wants it back | It tries again every 5 s | The new one was not confirmed, so there is nothing better |
| Ports during the trial | Neither the new nor the old address may be given to an engine | Berth may have to go back |
| A new Berth | Listens on loopback only and serves nothing | Until it is set up, nobody else needs to reach it |
| A bad `listen` in the file | Loopback too, and never the address of the host config | A mistake must not open Berth to more than was meant |
| A bad `usage_keep_days` | Counts as 0 | Any other number could delete totals |
| A missing `workloads.json` | An empty one is made while there is no `settings.json` either. Later it stops the start, as before | It holds all the workloads, so a missing one is a mistake once there were some |
| The way back from the command line | The file from before the last change, or the first addresses. Only while Berth is stopped | Berth has the settings in memory, and its next save would undo a repair |
| An import from before this part | Keeps the addresses that Berth has | The defaults would take it off the network |

**Not tried**: an IPv6 address, and any of this through a real reverse proxy or on macOS.

## Signing in with OpenID Connect

Issue 153, built on 2026-12-28 in `src/berth/openid_connect.py` and `sessions.py`. It follows the catalog's decision, [ModelHarbor's ADR 0008](https://github.com/cmacnichol/ModelHarbor/blob/main/docs/adr/0008-the-service-signs-people-in.md): optional, Berth is the provider's client itself, one group, no accounts or roles, and the admin key stays for programs and for the day the provider is down. How it is set up is in [configuration.md](configuration.md), the section of the same name.

| Question | Choice | Why |
|---|---|---|
| Where the settings are | In `settings.json` and the client secret in `keys.json`, edited in the web UI. The issue says the host config, and was written before issue 145 was built | One place for all settings. Who has the admin key could already do everything that the group may |
| Which one counts | The host config's, as a whole, before the one from the web UI (owner, 2026-12-29). It is read at each start and never taken over, unlike the other settings. The secret comes from a file that it names | A host can then be set up by a program, and stays as that says. Environment variables were considered and not chosen. Taking it over once would leave a copy behind that counts after it was taken out |
| Identity headers of a reverse proxy | Not used | Whatever reaches Berth without the proxy could send them |
| The signature of the ID token | Not checked. The provider's addresses have to be `https`, or on this host | Berth gets the token from the provider itself, never through the browser, and OpenID Connect Core 1.0 (3.1.3.7, 6) lets TLS stand in for the signature then. Checking it would need a cryptography package, which Berth does without. ModelHarbor checks it. The issuer, audience, time and nonce are checked |
| What is kept of a sign-in under way | A cookie in that browser for 10 minutes, `SameSite=Lax`, signed with a key made at the start | The browser comes back from another site and sends no `Strict` cookie. In Berth's memory, anybody could fill it without signing in |
| How it begins | With a `POST` from Berth's own page, that answers with the address to go to | The cross-site check holds for it, and the redirect address is that of the page, which is `public_url` when there is one |
| The session | The same as with the admin key: in memory, `Strict`, 12 hours. It ends when the settings or the client secret change | One kind of session. The provider is not asked again, so somebody taken out of the group can go on until it ends |
| Who somebody is | `preferred_username`, else `email`, `name` or `sub`. Only for the log and the top of the page | Berth keeps no record of who changed what |
| A sign-in that comes to nothing | The browser goes to a page of the UI with a code word, and the UI has the text | No text from outside is shown |

**Checked on 2026-12-28** with Keycloak 26.4.7 behind Traefik 3.6.7 with https, on Linux, with a scripted browser: a member and a non-member of the group, a used code, and signing in with the admin key while Keycloak is stopped. The way back from another site was also tried in a Chromium browser with a fake provider. **Not tried**: Authentik, Safari and Firefox.

## Keys that Berth keeps

The third part of issue 145, built on 2026-12-28: the inference keys, the catalog's token and oMLX's keys. `src/berth/key_store.py` has the file and the edits, `src/berth/keys.py` who may ask. How it is used is in [configuration.md](configuration.md), "Keys that Berth keeps". The owner had decided in the issue that a key can be set, replaced and removed and is never shown again, that keys are in files that only Berth's account can read, and that the admin key stays in a file outside the UI. The rest:

| Question | Choice | Why |
|---|---|---|
| Which file | One, `keys.json` in `data_dir`, that only Berth's account can read | An edit replaces it in one step. Apart from `settings.json`, so that a copy of the settings has no key |
| How a key is kept | An inference key as a digest, with SHA-256. One that Berth sends, as it is | Berth only compares an inference key. The keys are long and random, so a slow hash would only cost time at each request. For the others, encryption would need a key beside the file |
| Taking over | Each key once, by itself, as for the settings: the file remembers a key that was removed. So an oMLX that is added later has its key taken over then | A key that was taken back must not return with the next start |
| A key file with a mistake at the first start | Stops the start, as before | The operator is there, and has just written it |
| A `keys.json` that cannot be used | Berth starts with no key at all, and takes none over from the host config | One of those may have been taken back since. The admin key still opens the UI |
| What names an inference key | A random `id`, which a new key gets anew | Part of the key or its digest would tell something about it |
| The version of an edit | Made from the ids and names, apart from those of the entries and settings | It cannot be used to test a guess of a key |
| Two of Berth's keys that are the same | An edit is refused. If the admin file is given an inference key or the token later, that key opens only the clients' part, or the hooks not at all | As before: a key in the wrong place must not give more access |
| An edit that is based on an older version | Is refused, and the page shows the current keys. What was typed is gone, but a generated key stays in its form | A key should not stay on a page that is left open. A generated one may have been copied already, and has to be the one that is saved then |

### Generated keys

Built on 2026-12-31 (issue 201), in `src/berth/ui/keys.js`. `app.js` tells it when the page is left.

The owner decided:

| Question | Choice |
|---|---|
| Which keys | A new inference key has one in its form at once. Replacing one, and the catalog's token, have a **Generate** button and an empty field: for an inference key that still means "change only the name" |
| The form of a key | `berth-` and 32 random bytes in base64url, without padding |
| Whether it can be read | Yes, at once: it opens nothing until it is saved, and has to be selected by hand where the browser refuses to copy. A key that is typed stays hidden |

The rest:

| Question | Choice | Why |
|---|---|---|
| Where it is made | In the browser, with `crypto.getRandomValues`, and sent as a typed one is | That works over plain HTTP, the management API does not change, and no answer of Berth ever holds a key |
| Where it is kept | In a variable of the page and in the fields that show it. A visit to the page ends with leaving it, signing out or the end of the session, and all its keys go with it | It must not be in the browser's storage, an address or a message. The Keys page is drawn again after each save, so the form cannot be what keeps it |
| A form that is open when the session ends | Stays, with what was typed, but its generated key goes. The form for a new key gets another one and says so | Whoever comes to the computer next must not read a key. A key that was copied before is then not the one in the form |
| Several keys saved in one visit | Each stays until it is dismissed. One that is replaced or removed on the page goes | The first one may not be copied yet. One that no longer works would mislead |

## Engines that Berth keeps

The fourth part of issue 145, built on 2026-12-28: each engine with all its settings, in `settings.json` with the rest, and a page of its own. `src/berth/settings.py` keeps them, `src/berth/loads.py` changes the engines of the scheduler, without I/O, and `src/berth/custom_options.py` reads the custom options file. How it is used is in [configuration.md](configuration.md), "Engines", "Programs" and "Custom options".

The owner decided:

| Question | Choice | Not chosen |
|---|---|---|
| How an engine that is added in the UI gets its program (2026-12-28) | By a name from a list in the host config. No path is shown, and a new program takes an edit on the host | A path typed in the UI: whoever has the admin key could then start any program on the host. No new one-model engines in the UI |
| When a change counts (issue 145) | For new loads. What is loaded stays until it is idle | At once: it would end answers |
| Options that no support profile has (issue 145) | A file on the host, per engine, model and workload, that wins over the UI. Nothing in it is refused, and **Berth does not support it** | A field in the UI for them. A blocked list for the file: whoever writes it has the host already |

The rest:

| Question | Choice | Why |
|---|---|---|
| The programs of a host config that is there | Each is in the list under the name of its engine | An update needs no change of the host config |
| Another type for an engine, another address for an oMLX, or taking an oMLX away | Only while it has no model in memory. An edit that would do it is refused, with the engine's name | Berth would lose sight of models that still take memory there. An engine instance that Berth started can be watched to its end |
| A one-model engine that is removed while a model is loaded | It takes no new load. The scheduler keeps it, with its memory, until its last load is gone | No request is ended, and the memory stays counted |
| The program, and the cache sizes of Splash | Count as load settings | A load with another program has to be told apart from the one in memory |
| An engine that cannot be used at a start | Is left out, and the others serve. The next save leaves it out for good | One wrong engine should not stop every model. Keeping a form that nobody can read would block every later edit |
| Custom options in the UI | Their names, and where they come from | A value may be a key. Somebody who looks at a model has to see why it does not do what its settings say |
| A custom option that replaces what Berth sets | Is given to the engine in its place | The owner wants no exception. Berth then may not find the engine, and the load fails |
| When the file is read | At the start | It belongs to the host config, which is read then too |

# Hook contract (version 1)

How Berth and a catalog talk. All four hooks are built in Berth. What ModelHarbor still has to do is in [plan.md](plan.md), build step 4. A catalog is optional: with the local model source, none of this is used.

The split: **the catalog says which models exist and where their files are; Berth says how they are served.** Workloads, engine choice and engine profiles are Berth's and never come from the catalog.

## Transport

- HTTP with JSON, over loopback on the inference host, in both directions.
- Berth calls the catalog for **inventory** and **prepare**. The catalog calls Berth for **state** and **release**, on a loopback listener of Berth's that is separate from the address clients use. The hook paths below therefore never meet the client paths (`/v1/models`, `/v1/chat/completions`).
- A version number in the path: `/v1/...`.
- One shared token, which each side keeps for itself, sent as `Authorization: Bearer <token>`. It is not one of Berth's inference keys or its admin key: those do not work on the hooks, and the token works nowhere else. In Berth it is set on the Keys page, and a new one counts at once and the old one no longer.
- Every hook names a model by its catalog **alias**. An alias names the artifact's current revision; Berth does not choose revisions. The names clients use (workloads) appear only in state, and so do an engine's own names for models that are not Berth's loads.
- An alias can move to a newer revision while the older one is still loaded. So every artifact in an inventory or prepare answer also carries a **revision**: a string the catalog makes that names that exact artifact and never changes or gets reused. Berth does not interpret it. It keeps the revisions of the files a load uses and reports them in state.
- **No answer.** Only the statuses listed for a hook, with the body shown there, are answers. For inventory and state that is `200`. Anything else counts as no answer: no connection, a timeout, a body Berth cannot read, or any other status. The catalog's agent sends `502` while it cannot reach its own service. A `400`, `401`, `403`, `404`, `415` or `422` also counts, but points to a wrong token, setup or version, so Berth logs the status and shows it to the operator. Log neither the token nor the body.
- **Engine types** have the same names on both sides: `llama-server`, `mlx-serve`, `omlx`, `splash`, `basalt`, `crispasr` and `lm-studio`. `crispasr` was added on Berth's side first (issue 212). `basalt` is [goodmai/basalt](https://github.com/goodmai/basalt) for Apple silicon, not the CUDA engine of the same name. These are types, not the names Berth's host config gives its engines. State has both. Berth ignores a type it does not know.
- Neither side follows a redirect. Fields that a side does not know are ignored.
- **Roles** are `model`, `mmproj` (a projector), `ple`, `codec` and `draft`. `ple` is the GGUF file with a model's per-layer embedding table, for `llama-server --ple`. It is one file, and not the table of a Strata build, which has another format. `codec` is the one GGUF file that turns the output of a speech model into sound, often an artifact of its own, for `crispasr --codec-model`. There is one path for each role, and only what a model cannot be loaded without is a dependency.
- **Berth says which roles it knows** in the query of inventory and prepare, as a comma-separated list: `?roles=model,mmproj,ple,codec,draft`. Its order means nothing. Left out means `model,mmproj,draft`, as from an older Berth. The catalog ignores words it does not know, and an older catalog ignores the whole query. The catalog leaves a model out of the inventory when it needs a role that is not in the list, and prepare refuses it. So a model with a newer role is listed only when both sides know the role, the catalog's agent and its service included. Should one be listed all the same, Berth shows it as unavailable.
- **A role that Berth knows is not one that every engine takes.** That is Berth's to decide: it gives `ple` to `llama-server` only and `codec` to `crispasr` only, and a name that would use another engine is unavailable, with the reason.

## Inventory (Berth asks the catalog)

`GET /v1/inventory?roles=model,mmproj,ple,codec,draft` (see "Roles" under "Transport")

Polled on a timer and after a prepare. Berth writes the last answer it could use to disk and uses it when the catalog does not answer. An answer is used whole or not at all: with a required field missing in one entry, Berth keeps the inventory it had.

```json
{
  "host": "ai-01.example.lan",
  "generated_at": "2026-12-21T10:00:00Z",
  "models": [
    {
      "alias": "coder-large",
      "revision": "coder-large@3f2a9c1",
      "format": "gguf",
      "engines": ["llama-server"],
      "suggested_engines": [],
      "incompatible_engines": [],
      "bytes": 21474836480,
      "context_length": 131072,
      "context_bytes_per_token": 196608,
      "on_serving_tier": true,
      "files": { "model": "/opt/ai/models/hf/example/coder-large-GGUF/coder-large-Q5_K_M-00001-of-00002.gguf" },
      "dependencies": [],
      "drafts": [
        { "alias": "coder-draft", "revision": "coder-draft@b81e04d",
          "engines": ["llama-server"], "incompatible_engines": [], "bytes": 1073741824,
          "context_bytes_per_token": 24576,
          "on_serving_tier": true,
          "file": "/opt/ai/models/hf/example/coder-draft-GGUF/coder-draft-Q8_0.gguf" }
      ]
    }
  ]
}
```

- A model is listed when its artifact has a verified copy the catalog can bring to the serving tier. **It stays listed while an update of it waits or runs**, with the newer revision and `on_serving_tier: false`, also when that revision has no verified copy yet. Berth then asks prepare and holds the request, while it refuses one for a model that is not listed at once. Retired, removed and superseded artifacts are not listed. The catalog does not filter by engine: it does not know which engines the host has.
- `format` can be any word. Berth serves `gguf` and `mlx`, and shows a model of another format as unavailable. A model that makes images is an `mlx` model like any other, in every hook. Its folder may have a `config.json` only in subfolders, or none: `mlx-serve` takes both.
- `engines` is a hint: the engine types (see "Transport") the catalog expects the artifact to work with. It may be empty, which means unknown. It is partly the catalog's guess: an MLX model is listed for `omlx` when nothing better is known. So Berth uses it for one thing only: a model listed for nothing but types Berth cannot run is unavailable, unless Berth's own entries name an engine for it.
- `suggested_engines` is optional: the types in `engines` that the user chose in the catalog. Its order means nothing, and empty or left out means the user chose none. It is a suggestion: Berth follows it when neither the workload nor the model default names an engine ([design.md](design.md), "Which engine"). Drafts have no such field, because a draft runs on its model's engine.
- `incompatible_engines` is optional, on each model and on each draft: the types the user set to Denied in the catalog for that artifact (an older ModelHarbor calls it Does not work, and Allowed Works), and nothing the catalog worked out itself. Its order means nothing, and empty or left out means the user set none. No type is in it and also in `engines` or `suggested_engines` of the same entry. By itself Berth does not choose an engine of such a type for the model, nor such a draft for an engine of that type. It uses either when its own entries name it ([design.md](design.md), "Which engine", and "Which draft" below).
- `context_length` is optional, on each model: the most tokens the model was made for, prompt and answer together, as a whole number above 0. It is not what an engine or this host can give. The catalog leaves it out when it does not know, and never guesses. Anything else there counts as left out, and the rest of the answer is used. Berth shows it in the management API. Together with `context_bytes_per_token` it gives the context length of a name for which nobody has set one ([configuration.md](configuration.md), "The context length"), so a changed number can load a model again. It is also the most that Berth estimates for one request on an engine without the setting. More than 2^30 counts as left out.
- `context_bytes_per_token` is optional, on each model and on each draft: how many bytes one more token of one request takes in an engine's memory, with 16-bit values, as a whole number above 0 and at most 16 MiB. A draft's comes on top of its model's. It may be too high, as for a model with a sliding window, where it holds only until the window is full. The catalog leaves it out when it does not know. Anything else there counts as left out, and the rest of the answer is used. Berth estimates with it what a request will take ([design.md](design.md), "Counting what a load uses") and how long a context fits, and refuses nothing because of it. ModelHarbor does not send it yet (its issue 464).
- `on_demand_bytes` is optional, on each model, dependency and draft: how many of its `bytes` are a per-layer embedding table that `llama-server` can read from the file when it needs it, in place of holding it in memory. A whole number above 0 and never more than `bytes`. The catalog counts a table as its `llama-server` would with `--lazy-mode auto`, so only one of more than 4 GiB. It leaves the field out when there is none or it does not know. Anything else there counts as left out, and the rest of the answer is used. Berth reserves no memory for these bytes, but only when it is sure that the engine reads them that way ([design.md](design.md), "Tables that `llama-server` reads when it needs them").
- `dependencies` lists what the model always needs, such as an `mmproj`, each with `alias`, `revision`, `role` and `bytes`. One that is in the model's own files has the model's alias and revision, as the `ple` of a split build has:

  ```json
  {
    "alias": "chat-split", "revision": "chat-split@3f2a9c1", "format": "gguf",
    "engines": ["llama-server"], "bytes": 20920000000, "on_serving_tier": true,
    "files": {
      "model": "/opt/ai/models/hf/example/chat-GGUF/chat-Q4_K_S-00001-of-00002.gguf",
      "ple": "/opt/ai/models/hf/example/chat-GGUF/ngram/chat-ngram-Q8_0.gguf"
    },
    "dependencies": [
      { "alias": "chat-split", "revision": "chat-split@3f2a9c1", "role": "ple", "bytes": 21760000000 }
    ],
    "drafts": []
  }
  ```
- `drafts` lists every draft the catalog has matched to this exact artifact, with the engine types each works with. It may be empty. A draft for an MLX model may be for `omlx`, for `mlx-serve` or for both, and an empty list means that the catalog does not know. Listing a draft does not turn drafting on: Berth does, by the engine profile, or on a `splash` engine by itself. A draft bundled in the model's own files is listed with the model's own alias and revision.
- `on_serving_tier` means the model and all its `dependencies` have verified copies on the serving tier. `files` is present when it is true and gives one path per role: `model` is the first shard of a split GGUF or the folder of an MLX model. Each draft has its own `on_serving_tier` and, when that is true, `file`.
- `bytes` counts each file once: the model's `bytes` leave out a bundled draft, projector or `ple` that is listed separately. Berth adds up the parts a load uses, and knows a load's size from nowhere else. `0` means unknown: Berth then needs a stated size.

## Prepare (Berth asks the catalog)

`POST /v1/prepare?roles=model,mmproj,ple,codec,draft` with `{ "alias": "coder-large", "draft": "coder-draft", "request_id": "..." }`

The body has exactly these three fields. `draft` is the alias of one listed draft, or `null` when Berth has drafting off for the load. `request_id` is the same for each question about one load; the catalog needs it only for its log. The catalog makes the model, its dependencies and that draft ready.

Berth calls it for each load, before anything is evicted, and calls it again while the answer is `preparing` and the request is inside the hold. Calls that need the same copy join the work already running. A prepare without a draft does not wait for a draft copy.

| Answer | Meaning |
|---|---|
| `200` `{ "state": "ready", "files": { "model": "/opt/ai/models/...", "draft": "/opt/ai/models/..." }, "revisions": { "model": "coder-large@3f2a9c1", "draft": "coder-draft@b81e04d" } }` | Every required role has a verified serving-tier path. `draft` is present only when one was asked for. `revisions` has the same roles as `files` and names the artifact each path holds. Berth loads from these paths |
| `202` `{ "state": "preparing", "done_bytes": 1, "total_bytes": 2, "retry_after_s": 5 }` | The files are not ready yet, and nobody has to do anything for it. A copy is running, or waits for its turn, for room that queued work makes, for an agent, or for the older revision to be reported as unloaded. `done_bytes` can stay the same meanwhile, also at 0. Berth asks again while the request is inside the hold. The catalog need not set a limit: the hold limit is the limit. `waits_for_unload` is optional, see below |
| `409` `{ "state": "refused", "reason": "..." }` | The catalog cannot make a required file ready: somebody has to do something, or it will never serve it. A wait that ends by itself is not a refusal. Reasons include an unknown or retired artifact, an approval still pending, insufficient room, or a draft that does not match the model. Berth answers the client with the reason, on one line. Everything but plain words, numbers, names of model files and aliases that Berth knows is left out of it ([design.md](design.md), "The catalog's words"), so it should be a sentence that can be understood without paths and addresses |

A load needs several files: the model, its dependencies and the draft. One that needs somebody makes the whole answer a refusal, also while others are only waiting.

A load that no request waits for, such as that of a resident model or one started by hand, has no hold limit. Berth goes on asking for it while the answer is `preparing`.

**`waits_for_unload`**, `true` or `false`, may be in a `preparing` answer. `true` means: the catalog could go on now, but for files of another revision that are loaded. Berth then unloads the loads that have another revision of one of these files, when they are idle: never a resident one, and it does not drain a busy one. Without it, two workloads for one model with other load settings could hold up each other's update for ever. It is `false` when anything else is in the way too, such as the copy itself, room or an agent, because a model that answers must not go for a wait that goes on without it. Left out means `false`, so an older catalog changes nothing.

A `409` without `"state": "refused"` is no answer, not a refusal. A refusal stands for the requests that wait. The next request asks again, because a refusal can pass, such as an approval that is still pending.

**Paths** in either answer have to be absolute paths on this host without `..`: a `.gguf` file for a GGUF model, a projector, a `ple`, a `codec` or a GGUF draft, a folder for MLX. **The draft of a GGUF model may be a folder**: Splash takes its DFlash2 draft as one, also beside a GGUF model, and Berth then takes a folder and not a `.gguf` file. Berth looks at the text only and never at the file. An answer with another path is no answer.

**When `revisions` differ from the inventory's**, the alias has moved since. Berth asks for the inventory again, because only that has the sizes, and loads once both name the same revisions.

When the catalog does not answer (see "Transport"), Berth may use cached inventory paths only if they cover every role the load needs. The load then has the revisions from that same inventory, not from a later one. It does not use them once prepare has said something else about one of these files: `preparing`, or `ready` with another revision. The same goes for the files of an alias the catalog has had released. A file that is being replaced, or has been, has the same path as before. That ends when prepare says `ready` with the inventory's revision, or when the inventory has another one, and Berth remembers it across loads and restarts.

### Which draft

When `drafting` is on, as it is by default on a `splash` engine and else when the engine profile says so, Berth uses the draft the profile names, else the only listed draft that works with the chosen engine: one whose `engines` has that engine's type or is empty, and whose `incompatible_engines` does not have it. A draft that is named is used whatever these two say. A bundled draft has its model's `incompatible_engines`, so when Berth's own entries name an engine that is ruled out for the model, they have to name its bundled draft too. Berth records that choice when the workload or model default is saved, so a draft matched later changes nothing. With none, or with several and no name, the load fails with that reason. Berth never falls back to a plain load: serving with drafting off requires a request for a profile with drafting off, which Splash does not serve.

## State (the catalog asks Berth)

`GET /v1/state`

```json
{
  "host": "ai-01.example.lan",
  "memory": { "budget_bytes": 1, "used_bytes": 1 },
  "engines": [
    { "name": "llama-server", "kind": "one-model", "type": "llama-server", "reachable": true, "others": [] },
    { "name": "omlx", "kind": "multi-model", "type": "omlx", "reachable": true,
      "others": [ { "model": "chat-other-4bit", "path": "<tier root>/models/hf/example/chat-other-4bit" } ] }
  ],
  "workloads": [
    { "name": "coding-default", "alias": "coder-large", "draft": "coder-draft", "engine": "llama-server" },
    { "name": "chat-default", "alias": "chat-small", "draft": null, "engine": "omlx" }
  ],
  "loaded": [
    { "id": "7f3c", "names": ["coding-default"], "alias": "coder-large", "revision": "coder-large@3f2a9c1", "engine": "llama-server",
      "dependencies": [ { "alias": "coder-draft", "revision": "coder-draft@b81e04d", "role": "draft" } ],
      "in_flight": 1, "queued": 0, "last_request_at": "2026-12-21T10:00:00Z", "resident": false, "keep_loaded": "no" }
  ],
  "loading": [
    { "id": "7f3d", "names": ["chat-default"], "alias": "chat-small", "revision": "chat-small@90d7e55", "engine": "omlx",
      "dependencies": [],
      "in_flight": 0, "queued": 1, "last_request_at": "2026-12-21T10:00:05Z", "resident": false, "keep_loaded": "no" }
  ],
  "rejected": [ { "name": "example", "reason": "unknown setting" } ],
  "requests": {
    "since": "2026-12-21T09:00:00Z",
    "counts": [
      { "alias": "coder-draft", "revision": "coder-draft@b81e04d", "count": 42 },
      { "alias": "coder-large", "revision": "coder-large@3f2a9c1", "count": 42 }
    ]
  }
}
```

`workloads` lists every workload Berth holds, loaded or not, with the artifact it points to and the draft it would be served with. A workload that cannot be served now is still listed, with the draft its engine profile names and the reason under `rejected`. `draft` is `null` when drafting is off, or when it is on and no draft is named or can be chosen. `engine` is `null` when none can be chosen.

`loading` lists each load from the moment Berth has its file paths, from prepare or the cached inventory, and before it evicts anything or the engine opens a file. It moves to `loaded` when it can answer, and is dropped if the load fails. **It stays in `loaded` while it is being unloaded, until the engine has let go of its files**: the process of a one-model engine is gone, or a multi-model engine says that the model is out of memory. Both lists have the same shape, and a load keeps its `id` when it moves.

`id` is a string Berth makes for each load and never reuses, not even after a restart. Tell loads apart by `id` only: one alias can have several at once. `names` lists the workloads and aliases that share the load. It is empty when an edit has pointed them all elsewhere and the load is only finishing its requests or waiting to be unloaded.

While a multi-model engine does not answer (`reachable` is `false`), what Berth had loaded there stays in `loaded`: nobody can say that its files are closed. A one-model engine (`llama-server`, `mlx-serve`, `basalt`) is always `reachable`.

Each entry in `engines` has the engine's `type`, by the names under "Transport", and `others`: the models in its memory, or being loaded there, that are not Berth's loads. Something else loaded such a model, it is left from before Berth started, or its load failed in Berth while the engine went on with it. Berth unloads it once nobody uses it, and until then its files are open. `model` is the engine's name for it, not an alias. `path` is the model's folder as the engine gives it, unchanged, or `null` when Berth does not know it.

| `others` | Meaning |
|---|---|
| `[]` | Nothing else is in its memory. Always so for a one-model engine, whose processes are Berth's own, and for an engine that is not running: it refuses the connection |
| A list | These files are in use |
| `null` | Not known: the engine did not answer in time, refused Berth's key, or gave an answer Berth cannot read |
| Left out | A Berth from before 2026-12-24, which has no `type` either |

`others` is current: Berth asks the engine after the catalog's question has arrived. `reachable` is what Berth saw when it last looked, which it does every 2 seconds, so the two can disagree for a moment. While an engine has a model in memory, the model is in `loaded`, `loading` or `others` at every moment, and for a moment it can be in two of them.

A model whose files are still being prepared is in neither `loaded` nor `loading`. Each load's `dependencies` are the ones actually selected: a load with drafting off omits the draft. `revision`, on the load and on each dependency, names the files the engine was given. It does not change when the alias moves.

`workloads`, `loaded` and `loading` are always present, empty when there is nothing to report, and so are each load's `id`, `names`, `revision` and `dependencies`, and each dependency's `revision`. The catalog treats a state without them as unreadable. `last_request_at` is `null` for a load nobody has asked for yet, such as a resident one. `resident` is `true` only for a model that Berth never unloads for others and does not release. `keep_loaded` says more: `no`, `when_possible` or `always`, which is the same as `resident`. The catalog can ignore it. `rejected` has each name once, also aliases, with all its reasons in one text.

`requests` says how many requests each artifact has had. It is for the catalog's statistics, and protecting files does not depend on it. An older Berth leaves it out.

- **What counts**: a request that Berth hands to an engine, once, whatever the answer is, also when the engine gives none. One that Berth refuses, that runs out of its hold or whose client leaves before that is not counted. Neither is a measurement, which is Berth's own request ([http-api.md](http-api.md), "Measuring how fast a name answers"): it does not change `last_request_at` either. While it runs it is in `in_flight` or `queued`, and a release is refused for it as for any request.
- **For which files**: each artifact the load was given, so the model, its dependencies and its draft. One that is in a load twice, such as a model with a bundled draft, counts once.
- **By alias and revision**, as on the load that had the request, and not by load or workload. All loads of one revision add to the same count. It stays when they are unloaded, when a workload changes and when the alias moves. Only artifacts with at least one request are listed, so `counts` can be `[]`.
- **`since`** is when this Berth started. It keeps the counts in memory only, so they began at 0 then, and while `since` is the same they only go up. A different `since` means that they began again at 0.

**State can take up to 3 seconds**, so give it 5. While Berth waits for an answer to prepare, that answer may be a `ready` that is on its way, so Berth answers state once it knows. When that takes longer it sends `503`, which is no answer. In the same 3 seconds Berth asks its engines for `others`, all of them at once. For one that takes longer `others` is `null`, and the rest of state is still sent.

### Protecting files in use

The catalog's in-use guard covers every artifact in `workloads`, `loaded` and `loading`, with the drafts named there and the artifact's own dependencies. The catalog has no other record of workloads, so:

- While Berth cannot be read, the catalog keeps its last report.
- A model in `others` is in use like a load. The catalog protects the files in its `path`, whatever their alias and revision. With `path: null` it can be any model, so the whole serving tier is protected. With `others: null` the catalog changes no file there. A draft that such a model uses is not named.
- Before it removes or replaces a serving-tier file, the catalog follows the order below. Before it removes an artifact altogether, it needs a report that is not stale. **Without a current answer it does not go ahead.**
- A workload protects its alias's current artifact. An older revision is protected only while state lists that `revision` as loaded or loading, so a workload does not hold back updates of its model.
- A load keeps its revision until it is unloaded, and answers requests until then. The next load gets the alias's current revision. An update that needs the older files gone waits for the unload or, when a user started it, may ask for a release. When a request waits for the newer revision, prepare can say so with `waits_for_unload`.
- A `revision` the catalog does not know protects every revision of that alias.
- An artifact a workload points to cannot be removed. The user points the workload elsewhere in Berth first.
- A workload saved after the last reading of state finds its files gone at its next load. Prepare then brings them back or refuses with a reason.

**The order for removing or replacing a serving-tier file**, whoever or whatever started the change:

1. **Stop saying `ready`** for the file, and take its path out of the inventory, until the change is done or given up. A `ready` said before shows as a load in state, and none is said after. In the other order, Berth can be told `ready` between a reading of state and the change.
2. **Read state.** Go no further while the file is in use by the rules above. One exception: when a user started the change and only loads are in the way, the release may be asked to unload them.
3. **Ask for a release** of every alias whose files on the serving tier change. Without it, Berth can load a half-replaced file from the inventory it kept, if the catalog stops answering during the change. Go on only after a `200` for each.
4. **Read state again**, because a load may have started since step 2. Go no further while the file is in use, without exception.
5. **Change the files.**

- For a change that no user started, the catalog sends the release only when the state from step 2 shows no load of the alias, of any revision and also not as a dependency or draft. Such a release is not meant to unload anything.
- A load that starts after step 2 and is already idle at step 3 is unloaded all the same. That is accepted: a release does not know why it was sent, and the next request loads the model again once prepare says `ready`.

## Release (the catalog asks Berth)

`POST /v1/release` with `{ "alias": "coder-large" }`

Unloads every load of that alias, whatever its revision, including loads that use it as a dependency or as their draft. It takes an alias, not the name of a workload. Release does not change a workload, and it never drains a busy model. When the catalog sends one is in "Protecting files in use".

| Answer | Meaning |
|---|---|
| `200` `{ "state": "released" }` | Every such load is out of memory and its files are closed, or there was none. Berth has also written to its own disk that it may not load these files from the inventory it kept, so a crash or a restart of Berth does not undo the release |
| `409` `{ "state": "refused", "reason": "..." }` | One is loading (from when it is in `loading`), has a request in flight, is resident, is in an engine that does not answer, or is still being unloaded after 3 seconds. Or Berth could not write the release to its own disk, or not within those 3 seconds. The catalog leaves the files alone, shows its action as waiting and asks again. An idle model with `keep_loaded` of `when_possible` is released. Berth asks to have it prepared again once there has been room for it for a while, 30 s unless the host config says otherwise, and loads it only after `ready` |

- **All or none.** When one of several loads cannot be unloaded, none is, and `reason` names each that is in the way. The catalog cannot go ahead with one left, so the others go on answering.
- **A release does not unload a model in `others`**, and is not refused for one. The state that the catalog reads after it still shows the model.
- **An engine that does not answer** means `409` for every alias that has a load there, whatever that load was last doing. Nobody can say that its files are closed. It stays so until the engine answers again.
- `reason` is a sentence to show to the user. Its wording can change, so the catalog shows it and decides nothing by it.
- A load that is still being unloaded after 3 seconds goes on being unloaded, also when the catalog has stopped waiting. The 3 seconds are for the unloading and the writing together.
- **A `409` because of Berth's disk** can come after the loads were unloaded. They are not loaded again for that. Each new release tries to write again, and has nothing to write once it is there.
- **A `200` is about that moment.** A request that arrives during or after a release makes a new load, which starts with prepare, so the catalog decides whether it gets the files. The catalog still reads state before it touches a file.
- A model whose files are being prepared is not loading yet and does not stop a release.
- After a `200`, Berth does not load that alias's files from the inventory's paths while the catalog does not answer, until prepare has said `ready` for them (see "Prepare"). While Berth runs, that is so after a `409` because of its disk too.
- Anything but `200` and `409` means that nothing was decided: `400` for a body without an `alias`, `401` for another token.

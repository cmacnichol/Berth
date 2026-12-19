# Hook contract (draft, version 1)

How Berth and a catalog talk. This is a draft: field names may change until build step 2 in [plan.md](plan.md) is done, and nothing here is implemented.

## Transport

- HTTP with JSON, over loopback on the inference host, in both directions.
- Berth calls the catalog for **inventory** and **prepare**. The catalog calls Berth for **state** and **release**, on a loopback listener of Berth's that is separate from the address clients use. The hook paths below therefore never meet the client paths (`/v1/models`, `/v1/chat/completions`).
- A version number in the path: `/v1/...`.
- One shared token, read from a file by each side and sent as `Authorization: Bearer <token>`. It is not one of Berth's inference keys or its admin key.
- A **name** is what a client asks for (a workload or an alias). An **alias** names the artifact behind it. Inventory and prepare work by name; release works by alias.

## Inventory (Berth asks the catalog)

`GET /v1/inventory`

Polled on a timer and after every prepare. Berth writes the last answer to disk and uses it when the catalog does not answer.

```json
{
  "host": "ai-01.example.lan",
  "generated_at": "2026-12-19T10:00:00Z",
  "models": [
    {
      "name": "coding-default",
      "kind": "workload",
      "alias": "coder-large",
      "engine": "llama-server",
      "profile": { "context_length": 32768, "parallel": 2, "idle_unload_s": 900, "resident": false },
      "format": "gguf",
      "bytes": 21474836480,
      "on_serving_tier": true,
      "files": { "model": "/opt/ai/models/hf/example/coder-large-GGUF/coder-large-Q5_K_M-00001-of-00002.gguf",
                 "draft": "/opt/ai/models/hf/example/coder-draft-GGUF/coder-draft-Q8_0.gguf" },
      "dependencies": [ { "alias": "coder-draft", "role": "draft", "bytes": 1073741824 } ]
    }
  ]
}
```

- `kind` is `workload` or `alias`. The LLM gateway is given workloads only; Berth's own `/v1/models` lists both.
- A name is listed only when its artifact has a verified copy the catalog can bring to the serving tier and an engine on this host can serve its format. Retired, removed and superseded artifacts are not listed, and a dependency is not listed under its own name.
- `engine` is the catalog's choice (the workload's engine, else the artifact's default, else the catalog's default for the host). Berth does not choose; it rejects a model whose engine is not in its host config.
- `files` is present when `on_serving_tier` is true: one path per role (`model`, and a role per dependency such as `draft` or `mmproj`). `model` is the first shard of a split GGUF, or the folder of an MLX model. Berth loads from these paths when the catalog does not answer prepare. (Proposal; to be confirmed against both engines.)
- `bytes` and each dependency's `bytes` are file sizes. Berth adds them for the load's size.
- `profile` holds only settings from the fixed list for the engine's kind. Berth rejects a model whose profile has an unknown setting or a value out of range, and reports it in state.

## Prepare (Berth asks the catalog)

`POST /v1/prepare` with `{ "name": "coding-default", "request_id": "..." }`

Berth calls it for each load, before anything is evicted, and calls it again while the answer is `preparing` and the request is inside the hold. Safe to repeat: every call for the same artifact joins the work already running, and none starts a second copy.

| Answer | Meaning |
|---|---|
| `200` `{ "state": "ready", "files": { "model": "/opt/ai/models/...", "draft": "/opt/ai/models/..." } }` | Files are on the serving tier. Berth loads from these paths (same shape as `files` in the inventory) |
| `202` `{ "state": "preparing", "done_bytes": 1, "total_bytes": 2, "retry_after_s": 5 }` | A copy is running. Berth asks again while the request is inside the hold |
| `409` `{ "state": "refused", "reason": "..." }` | The catalog will not make it ready (retired, waiting for the user's approval, no room). Berth answers the client with the reason |

The catalog must not remove or replace the files of a model while Berth's state reports it loaded or loading, however the load began (after a prepare, or from the last inventory while the catalog was down). To replace or remove them it asks for a release first.

## State (the catalog asks Berth)

`GET /v1/state`

```json
{
  "host": "ai-01.example.lan",
  "memory": { "budget_bytes": 1, "used_bytes": 1 },
  "engines": [ { "name": "omlx", "kind": "multi-model", "reachable": true } ],
  "loaded": [
    { "name": "coding-default", "alias": "coder-large", "engine": "llama-server",
      "in_flight": 1, "queued": 0, "last_request_at": "2026-12-19T10:00:00Z", "resident": false }
  ],
  "rejected": [ { "name": "example", "reason": "unknown setting" } ]
}
```

## Release (the catalog asks Berth)

`POST /v1/release` with `{ "alias": "coder-large" }`

Unloads every load of that artifact, including loads that use it as a dependency. `200` when all are unloaded or none was loaded. `409` with a reason while a request is in flight or when the model is resident; the catalog shows its action as waiting and asks again.

## Static inventory

With no catalog, Berth reads the inventory document above from a file. Every model in it must have `files` and already be on the host; there is no prepare, state reader or release.

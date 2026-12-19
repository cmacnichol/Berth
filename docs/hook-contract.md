# Hook contract (draft, version 1)

How Berth and a catalog talk. This is a draft: field names may change until build step 2 in [plan.md](plan.md) is done, and nothing here is implemented.

## Transport

- HTTP with JSON, over loopback on the inference host.
- A version number in the path: `/v1/...`.
- Each side reads a shared token from a file and sends it as `Authorization: Bearer <token>`.
- Berth calls the catalog for **inventory** and **prepare**. The catalog calls Berth for **state** and **release**.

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
      "dependencies": [ { "alias": "coder-draft", "role": "draft", "bytes": 1073741824 } ]
    }
  ]
}
```

- `kind` is `workload` or `alias`. The LLM gateway is given workloads only; Berth's own `/v1/models` lists both.
- A name is listed only when its artifact has a verified copy the catalog can bring to the serving tier and an engine on this host can serve its format. Retired, removed and superseded artifacts are not listed, and a dependency is not listed under its own name.
- `profile` holds only settings from the fixed list for the engine's kind. Berth rejects a model whose profile has an unknown setting or a value out of range, and reports it in state.

## Prepare (Berth asks the catalog)

`POST /v1/prepare` with `{ "name": "coding-default", "request_id": "..." }`

Called once per load, before anything is evicted. Safe to repeat: a second call for the same artifact joins the one running.

| Answer | Meaning |
|---|---|
| `200` `{ "state": "ready", "files": { "model": "/opt/ai/models/...", "draft": "/opt/ai/models/..." } }` | Files are on the serving tier. Berth loads from these paths |
| `202` `{ "state": "preparing", "done_bytes": 1, "total_bytes": 2, "retry_after_s": 5 }` | A copy is running. Berth asks again while the request is inside the hold |
| `409` `{ "state": "refused", "reason": "..." }` | The catalog will not make it ready (retired, waiting for the user's approval, no room). Berth answers the client with the reason |

The catalog must not remove or replace the files of a model it answered `ready` for while Berth reports it loaded.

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

Unloads the model. `200` when it is unloaded or was not loaded. `409` with a reason while a request is in flight or when the model is resident; the catalog shows its action as waiting and asks again.

## Static inventory

With no catalog, Berth reads the inventory document above from a file, with a `files` object on each model in place of prepare. Every listed model must then already be on the host.

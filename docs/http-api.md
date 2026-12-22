# HTTP API

What Berth answers on the `listen` address of the host config. The reasons are in [design.md](design.md), "How Berth answers". The hooks the catalog uses are separate and not built yet ([hook-contract.md](hook-contract.md)).

Every request needs `Authorization: Bearer <key>`. There are two kinds of key, and neither opens the other's part ([configuration.md](configuration.md), "Key files").

## With an inference key

| Endpoint | For a model with `task` |
|---|---|
| `POST /v1/chat/completions` | `chat` |
| `POST /v1/completions` | `chat` |
| `POST /v1/responses` | `chat` |
| `POST /v1/embeddings` | `embeddings` |
| `POST /v1/rerank` | `rerank` |
| `GET /v1/models` | |

The `model` field names a workload or an alias. Berth replaces it with the name the engine knows and passes everything else on as it is, in both directions. No status is sent before the engine answers.

`/v1/models` is the OpenAI list with every workload and alias. Each entry has a `berth` object:

| Field | Value |
|---|---|
| `kind` | `workload` or `alias` |
| `task` | `chat`, `embeddings` or `rerank`; `null` when the name cannot be served |
| `ready` | Whether the name can be served. When it is `false`, a request gets the reason |
| `load` | `unloaded`, `waiting` (for room in memory), `loading`, `loaded` or `unloading` |

## With the admin key

| Endpoint | What it does |
|---|---|
| `GET /api/v1/state` | Memory used in each part of the budget, the workloads, every load with its requests, the names that cannot be served (`rejected`) and those whose last load failed (`failed`), with the reasons |
| `POST /api/v1/loads/<id>/unload` | Unloads a load, resident or not. A busy one is drained first: the answer is `202` at once, and state shows what it still waits for. `404` when there is no such load, `409` while it is waiting, loading or unloading |

## Errors

Berth's own errors have the shape OpenAI clients expect: `{"error": {"message", "type", "param", "code"}}`. An error from the engine is passed on unchanged.

| Status | `code` | When |
|---|---|---|
| `400` | None | The body is not a JSON object with one `model` name, or cannot be decompressed |
| `400` | `wrong_task` | The model is for another task than the endpoint |
| `401` | `invalid_api_key` | No key, or one that does not open this endpoint |
| `404` | `model_not_found` | No workload or alias has this name |
| `404`, `405` | None | No such endpoint, or not with this method |
| `413` | None | The request is above 128 MB, after decompression |
| `502` | `load_failed` | The engine did not start, or ended. The next request tries again |
| `502` | None | The engine did not answer a request that was forwarded to it |
| `503` | `model_not_ready` | The hold limit passed. With `Retry-After: 10`. The load goes on |
| `503` | `model_unavailable` | The name cannot be served, or can never fit. No `Retry-After`: trying again is no use |
| `503` | `shutting_down` | Berth is stopping. With `Retry-After: 10` |

When the engine ends in the middle of an answer, Berth cuts the connection, so that the answer does not look complete.

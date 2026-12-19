# Berth

Berth is a front door for the inference engines on one host. A client asks for a model by name on one OpenAI-compatible address. Berth picks the engine, loads the model if it is not loaded, holds the request until the model is ready, and forwards it. It keeps the loaded models inside a memory budget.

**Status: design only.** Nothing is served yet. The design is in [docs/design.md](docs/design.md) and the build order in [docs/plan.md](docs/plan.md).

## What it does and does not do

| Berth does | Berth leaves to others |
|---|---|
| Starts one `llama-server` process per model and stops it | Downloading, copying, verifying and deleting model files (a catalog such as [ModelHarbor](https://github.com/cmacnichol/ModelHarbor)) |
| Loads and unloads models inside a multi-model engine such as oMLX | Routing between hosts and cloud providers, client keys, spend limits (an LLM gateway) |
| Holds a request while a model loads | Deciding which models exist and which engine settings they get (the catalog) |
| Decides which loaded model leaves memory | Keeping a multi-model engine's own process running (the service manager) |

Berth asks a catalog two things over a small HTTP contract: what can be served, and to make one model's files ready. See [docs/hook-contract.md](docs/hook-contract.md). Without a catalog it reads the same inventory from a file.

## Commands

```powershell
uv sync; uv run pytest; uv run ruff check
uv run berth --version
```

## Licence

MIT. See [LICENSE](LICENSE).

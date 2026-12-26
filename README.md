![AI Assisted](https://img.shields.io/badge/AI-Assisted-blueviolet)

# Berth

Berth is a front door for the inference engines on one host. A client asks for a model by name on one OpenAI-compatible address. Berth looks up which model and engine that name stands for, loads the model if it is not loaded, holds the request until it is ready, and forwards it. It keeps the loaded models inside a memory budget.

## Status

**Berth serves GGUF models with `llama-server`, and MLX models with oMLX or `mlx-serve`.** Models and workloads are edited while it runs, in a small web UI or through the management API behind it. It has been tested on Windows and on macOS, which it is made for, there also with a real oMLX, and on Linux with `llama-server` on the CPU. `mlx-serve` is new: a real one has only answered a few chat requests on macOS, and the rest, drafts, embeddings and making images, has been tested with a stand-in. Berth can also take its models from a catalog. That has been tested on Windows, and has served two models on macOS, but not yet with a real oMLX. The repository also holds the design, the contract with the catalog, and research. The build order is in [docs/plan.md](docs/plan.md).

| Step | What | State |
|---|---|---|
| 1 | Front door with `llama-server` only, models and workloads from a hand-written file | Built, run on Windows and macOS |
| 2 | Management API and a small web UI to register models and edit workloads | Built, run on Windows and macOS |
| 3 | oMLX: load and unload through its API, inside the shared memory budget | Built and run with a real oMLX, drafting included |
| 4 | An optional catalog (ModelHarbor) as the source of models | Built, tested on Windows. On macOS, two models served so far |
| 5 | Sync workload names to the LLM gateway | Not started |
| 6 | One UI for the Berths of several inference hosts | Not planned until there is a second host |

## What it will and will not do

| Berth | Left to others |
|---|---|
| Starts one `llama-server` or `mlx-serve` process per model and stops it | Downloading, copying, verifying and deleting model files (a catalog such as [ModelHarbor](https://github.com/cmacnichol/ModelHarbor)) |
| Loads and unloads models inside a multi-model engine such as oMLX | Routing between hosts and cloud providers, client keys, spend limits (an LLM gateway) |
| Holds a request while a model loads | Finding and choosing models to keep (you, or a catalog) |
| Keeps the workloads: which model, engine and settings each client-facing name gets | Installing engines and defining how they are started (the host config) |
| Decides which loaded model leaves memory | Keeping a multi-model engine's own process running (the service manager) |

Berth never opens, writes, moves or deletes a model file (it lists names and sizes in the folders you give it), and it does not store or log request or response bodies. Engines have rules of their own. `llama-server` and `mlx-serve` write requests to disk only when you give them an option for that. **oMLX does it by default**, and keeps the text of requests to `/v1/responses` with their answers. What each engine keeps, and what you can do about it, is in [docs/configuration.md](docs/configuration.md), "What engines keep of requests".

## How a request flows

With a catalog connected. Without one there is no prepare: Berth loads the registered files.

```mermaid
flowchart TD
    C[Client] --> G[LLM gateway]
    G --> B{Berth: is the model loaded?}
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

A request for a loaded model calls no hook, so a loaded model keeps answering when the catalog is down. The decisions behind this, and the options not chosen, are in [docs/design.md](docs/design.md).

## With or without a catalog

**Alone**: you put model files on disk, register them in Berth and create workloads, in its web UI or through the management API.

**With a catalog**: the catalog supplies the models, and Berth still owns the workloads. Berth asks it two things over a small HTTP contract: which models exist (**inventory**), and to make one model's files ready (**prepare**). The catalog reads Berth's **state** and may ask it to **release** a model. The contract is in [docs/hook-contract.md](docs/hook-contract.md).

[ModelHarbor](https://github.com/cmacnichol/ModelHarbor) is the catalog Berth is built against. Its inventory and prepare work with Berth, and what Berth needed from it for real use is built. What has not been tried yet is in [docs/plan.md](docs/plan.md), "Unverified".

## Configuration

Berth reads two files. Every setting, default and unit is in [docs/configuration.md](docs/configuration.md).

- The **host config** (YAML) holds the listen address, key files, the memory budget, the model folders, and each engine with its command template and allowed settings. Copy [config/berth.example.yml](config/berth.example.yml) to `config/berth.yml`, which Git ignores, and set real values there.
- The **models and workloads file** (`workloads.json` in the data folder) holds the registered models, their defaults and the workloads. Start with `{ "version": 1 }`; while Berth runs, only Berth writes it.

Check both without starting anything:

```powershell
uv run berth check --config config/berth.yml
```

## Running

```powershell
uv run berth serve --config config/berth.yml
```

Point an OpenAI-compatible client at `http://<listen address>/v1`, with a key from the inference key file and a workload's name as the model. Ctrl-C lets running answers end, then stops the engines. The endpoints and errors, and the management API with the admin key, are in [docs/http-api.md](docs/http-api.md); [docs/smoke-test.md](docs/smoke-test.md) is a complete example with one local model.

To install Berth on a host without this repository, run it as a service, update it and back it up, see [docs/configuration.md](docs/configuration.md), "Installing, updating and going back".

## Development

Requires Python 3.12 or later and [uv](https://docs.astral.sh/uv/).

```powershell
uv sync
```

```powershell
uv run pytest
```

```powershell
uv run ruff check
```

```powershell
uv run berth --version
```

Conventions and guardrails for contributors and coding agents are in [AGENTS.md](AGENTS.md); the vocabulary is in [CONTEXT.md](CONTEXT.md).

## Documentation

| Document | Holds |
|---|---|
| [docs/plan.md](docs/plan.md) | Build order, what is unverified, open questions |
| [docs/configuration.md](docs/configuration.md) | The commands, both files and every setting, installing, running as a service, backup |
| [docs/http-api.md](docs/http-api.md) | Endpoints, the model list, the management API and errors |
| [docs/smoke-test.md](docs/smoke-test.md) | Checking a real model by hand |
| [docs/omlx-check.md](docs/omlx-check.md) | Checking a real oMLX by hand |
| [docs/mlx-serve-check.md](docs/mlx-serve-check.md) | Checking a real `mlx-serve` by hand, alone and beside the other engines |
| [docs/mlx-serve-images-check.md](docs/mlx-serve-images-check.md) | Trying image models on `mlx-serve` by hand, then with Berth. Not run yet |
| [docs/demo.md](docs/demo.md) | Trying the web UI with made-up models and fake engines |
| [docs/design.md](docs/design.md) | Every decision and why |
| [docs/hook-contract.md](docs/hook-contract.md) | The contract with the catalog |
| [docs/research/](docs/research/) | Research behind the design: llama-swap, the LLM gateway, existing projects, metrics, ModelHarbor's earlier design. Read from documentation and source, not from runs |
| [CONTEXT.md](CONTEXT.md) | Glossary |

## Licence

MIT. See [LICENSE](LICENSE).

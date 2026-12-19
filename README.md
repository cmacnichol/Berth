![AI Assisted](https://img.shields.io/badge/AI-Assisted-blueviolet)

# Berth

Berth is a front door for the inference engines on one host. A client asks for a model by name on one OpenAI-compatible address. Berth finds the engine for that model, loads the model if it is not loaded, holds the request until it is ready, and forwards it. It keeps the loaded models inside a memory budget.

## Status

**Design only. Nothing is served yet.** The repository holds the design, a draft contract with the catalog, research, and a Python skeleton whose only command prints its version and help. The build order is in [docs/plan.md](docs/plan.md); the next task is step 1.

| Step | What | State |
|---|---|---|
| 1 | Front door with a static inventory file and `llama-server` only | Not started |
| 2 | Inventory and prepare against a catalog; release | Not started |
| 3 | oMLX: load and unload through its API, inside the shared memory budget | Not started |
| 4 | In the catalog: workload pages, then a sync of workload names to the LLM gateway | Not started |

## What it will and will not do

| Berth | Left to others |
|---|---|
| Starts one `llama-server` process per model and stops it | Downloading, copying, verifying and deleting model files (a catalog such as [ModelHarbor](https://github.com/cmacnichol/ModelHarbor)) |
| Loads and unloads models inside a multi-model engine such as oMLX | Routing between hosts and cloud providers, client keys, spend limits (an LLM gateway) |
| Holds a request while a model loads | Deciding which models exist and which engine settings they get (the catalog) |
| Decides which loaded model leaves memory | Keeping a multi-model engine's own process running (the service manager) |

Berth never reads, writes, moves or deletes a model file, and it does not store or log request or response bodies.

## How a request will flow

```mermaid
flowchart TD
    C[Client] --> G[LLM gateway]
    G --> B{Berth: is the model loaded?}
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

A request for a loaded model calls no hook, so a loaded model keeps answering when the catalog is down. The decisions behind this, and the options not chosen, are in [docs/design.md](docs/design.md).

## The catalog

Berth asks a catalog two things over a small HTTP contract: what can be served (**inventory**), and to make one model's files ready (**prepare**). The catalog reads Berth's **state** and may ask it to **release** a model. The draft is in [docs/hook-contract.md](docs/hook-contract.md); its field names may change until step 2 is built. Without a catalog, Berth is designed to read the same inventory from a file.

[ModelHarbor](https://github.com/cmacnichol/ModelHarbor) is the catalog Berth is built against. Its side of the contract is not built yet either.

## Configuration

[config/berth.example.yml](config/berth.example.yml) sketches the host config: the listen address, key files, the hold limit, the memory budget, the catalog's address, and each engine's kind, address, command template and allowed settings. **Nothing reads this file yet**, and its keys may change as step 1 is built. Real values go in `config/berth.yml`, which Git ignores.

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
| [docs/design.md](docs/design.md) | Every decision and why |
| [docs/hook-contract.md](docs/hook-contract.md) | The draft contract with the catalog |
| [docs/research/](docs/research/) | Research behind the design: llama-swap, the LLM gateway, existing projects, ModelHarbor's earlier design. Read from documentation and source, not from runs |
| [CONTEXT.md](CONTEXT.md) | Glossary |

## Licence

MIT. See [LICENSE](LICENSE).

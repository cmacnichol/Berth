# Berth repository guidelines

Berth is a front door for the inference engines on one host. Use the vocabulary in [CONTEXT.md](CONTEXT.md) exactly. In particular: an **engine** is a configured inference server and an **engine instance** is one running process; **resident** is about memory and has nothing to do with where files are stored; the **catalog** owns model files and Berth never touches them.

## This repo is public

- Tracked files use placeholders: `*.example.lan` hostnames, `192.0.2.0/24` addresses (RFC 5737), `<service-user>`-style tokens, and generic role names (inference host, gateway host, LLM gateway, catalog, provisioning repo).
- Real hostnames, addresses, account names and key locations live only in gitignored files: `config/berth.yml`, `*.local.md` and `local/`.
- Before committing, search the diff for real values.

## Where things stand

[docs/plan.md](docs/plan.md) holds the build order and what is unverified. [docs/design.md](docs/design.md) holds the decisions and why. [docs/hook-contract.md](docs/hook-contract.md) is the contract with the catalog. Update the owner of a fact; do not repeat it elsewhere.

## Guardrails

- **Berth never reads, writes, moves or deletes a model file.** It passes the paths the catalog gives it to an engine.
- **No free-text engine arguments.** An engine profile holds only named settings from the fixed list for its engine kind; the command template lives in the host config.
- **A request for a loaded model calls no hook.** The catalog being down must not stop a loaded model from answering.
- **Never evict a model with a request in flight, or a resident model.**
- **Request and response bodies are not stored or logged.** Only the `model` field of a request is read.
- **Secrets** come from files or environment variables, never command-line arguments or committed files.
- **Ask before changing a real inference host**: its services, firewall, engine configuration or LLM gateway.
- **Commit** only when the user asks.

## Conventions

- Python 3.12+, typed, `ruff` clean. The memory and eviction logic stays pure (no I/O) so it is fully unit-tested.
- Before reporting a change as done: `uv run pytest` and `uv run ruff check`.
- LF line endings (`.gitattributes`).

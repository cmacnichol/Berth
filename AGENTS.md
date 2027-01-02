# Berth repository guidelines

Berth is a front door for the inference engines on one host: it receives a model request, picks the engine, loads the model, holds the request until it is ready, forwards it, and keeps loaded models inside a memory budget. Use the vocabulary in [CONTEXT.md](CONTEXT.md) exactly. In particular: an **engine** is a configured inference server and an **engine instance** is one running process; **resident** is about memory and has nothing to do with where files are stored; an **alias** names an artifact and a **workload** names what clients ask for and belongs to Berth; the **catalog** is optional, owns model files and knows nothing of engines or workloads.

## Start here

`berth check` validates the configuration and `berth serve` serves models with `llama-server`, `mlx-serve`, Basalt, Splash, CrispASR (for audio only) and oMLX, from the local model source or the catalog. Models and workloads are edited while it runs through the management API: `src/berth/management.py` (endpoints), `src/berth/entries.py` (checks, versions, writing the file), `src/berth/settings.py` (the settings that Berth keeps itself, the engines and addresses among them, in `settings.json`), `src/berth/client_side.py` (the listeners for clients, and the trial of new addresses) and `src/berth/sessions.py` (browser sessions; `openid_connect.py` signs in with a provider). The web UI is plain files in `src/berth/ui/`, served by `src/berth/web_ui.py`, with no build step. A request goes through `src/berth/front_door.py` (endpoints, errors, and who may ask: `keys.py` has the admin key, and `key_store.py` the keys that Berth keeps itself, in `keys.json`, with the names of their clients), `src/berth/load_runner.py` (schedules loads; the rules are in `loads.py`, with what loads use in `use.py`, a reservation of the host in `reservation.py` and the list of recent events in `events.py`), `src/berth/engines.py` (picks the engine: `launcher.py` runs one-model engines, `support.py` says what a support profile is, with what only `llama-server` needs in `llama_server_program.py` what only `mlx-serve` needs in `mlx_serve_program.py` what only Basalt needs in `basalt_program.py` and what only Splash needs in `splash_program.py`; `omlx.py` attaches to oMLX, with the draft rules in `omlx_drafts.py`, the engine options in `omlx_options.py`, what they replaced in `omlx_settings.py` and those for single requests in `omlx_profiles.py`) and `src/berth/forward.py` (passes the answer on; `model_field.py` finds the model's name in a JSON request and `model_part.py` in a form, that of an image edit or of a recording; `answer_model.py` puts the client's model name in it). The custom options file of the host is read in `src/berth/custom_options.py`. How long a stop of Berth may take as a whole is in `src/berth/stopping.py`. What counts as an engine's version is in `src/berth/versions.py`, and `src/berth/program_versions.py` asks the programs for theirs. `src/berth/speed.py` measures how fast a name answers, with a request of Berth's own. The usage totals are counted in `front_door.py` and kept by `src/berth/usage.py` in the file of `usage_file.py`; `src/berth/history.py` keeps the last requests and the loads' rates in memory; what an answer says of its tokens and errors is in `answer_facts.py`. The converter, `berth videos`, is a program of its own that asks Berth as a client: `src/berth/video_jobs.py` (its jobs, endpoints and settings), `src/berth/video_answer.py` (reads the engine's streamed answer) and `src/berth/video_file.py` (`ffmpeg`). What may go into the log, and its shared parts, are in `src/berth/logs.py`; `plain_text.py` lets through what may be shown of a text in the catalog's words. With the catalog source, `src/berth/catalog.py` asks for the inventory (`inventory.py` reads and keeps it, `doubts.py` remembers what it may be wrong about) and prepares each load's files, and `src/berth/hooks.py` answers the hooks the catalog calls, state and release, also when their address changes (`addresses.py` takes one). Read in this order:

1. [docs/plan.md](docs/plan.md): build order, what is unverified, open questions. **Build steps 1 to 4 are built and have run on macOS with real engines, step 4 with a test ModelHarbor (2026-12-25). With the catalog source, Berth is installed on the inference host since 2026-12-23, since 2027-01-01 at `v1.0.0rc3`, and has served models there, without oMLX. The newest candidate for the first release, 1.0, is `v1.0.0rc4`: [CHANGELOG.md](CHANGELOG.md) says what is in it and what has not been checked with a real engine.**
2. [docs/design.md](docs/design.md): every decision and why, with the options not chosen.
3. [docs/hook-contract.md](docs/hook-contract.md): the contract with the catalog.
4. [docs/configuration.md](docs/configuration.md): the files Berth reads and every setting, and how Berth is installed, run as a service and backed up. [config/berth.example.yml](config/berth.example.yml) is the host config to copy, and [config/berth.first-start.example.yml](config/berth.first-start.example.yml) one with every setting; the service examples and an example of the custom options file are beside it.
5. [docs/integration.md](docs/integration.md): linking Berth to ModelHarbor. [docs/http-api.md](docs/http-api.md): the endpoints, the model list, the management API and every error. [docs/smoke-test.md](docs/smoke-test.md) checks a real model by hand, [docs/omlx-check.md](docs/omlx-check.md) a real oMLX, [docs/mlx-serve-check.md](docs/mlx-serve-check.md) a real `mlx-serve`, also beside the other engines, and [docs/mlx-serve-images-check.md](docs/mlx-serve-images-check.md) its image models. [docs/gateway-pilot.md](docs/gateway-pilot.md) is the pilot through the LLM gateway, with the way back. Nobody has run the last two yet. [docs/videos.md](docs/videos.md) is the converter for videos. [docs/demo.md](docs/demo.md) starts a Berth with made-up models and fake engines: use it to look at a change of the web UI.
6. `CONTEXT.local.md`, when it exists: real paths and host facts.

Background, in [docs/research/](docs/research/):

| File | Holds |
|---|---|
| [2026-12-18-analysis.md](docs/research/2026-12-18-analysis.md) | The reasoning that led to a separate project, with size estimates |
| [2026-12-18-llama-swap-features.md](docs/research/2026-12-18-llama-swap-features.md) | What llama-swap does: the behaviour Berth replaces |
| [2026-12-18-llm-gateway-manifest.md](docs/research/2026-12-18-llm-gateway-manifest.md) | What the LLM gateway (Manifest) can and cannot do, its timeouts and admin API |
| [2026-12-18-existing-projects-survey.md](docs/research/2026-12-18-existing-projects-survey.md) | Other projects considered, and why none fits |
| [2026-12-18-modelharbor-code-inventory.md](docs/research/2026-12-18-modelharbor-code-inventory.md) | What ModelHarbor's code has today that the hooks build on |
| [2026-12-24-metrics-standards.md](docs/research/2026-12-24-metrics-standards.md) | How Prometheus, OpenTelemetry and Grafana do metrics today, what other engines and gateways offer, and what that means for Berth's metrics and usage totals |
| [2026-12-28-mlx-serve-video.md](docs/research/2026-12-28-mlx-serve-video.md) | Video with `mlx-serve`: requests, models with their licences, and the time and memory of real videos, alone and through Berth |
| [modelharbor-earlier-serving-design.md](docs/research/modelharbor-earlier-serving-design.md) | ModelHarbor's superseded design, with its llama-swap test results and its oMLX and LM Studio research |

The research was read from documentation and source, not run. Check a fact against the engine before building on it.

## Related repositories

Berth is one of three repositories that together run the inference host. Each owns different facts; change a fact in the repository that owns it.

### ModelHarbor (the catalog)

Public: <https://github.com/cmacnichol/ModelHarbor>. A model browser, catalog and storage-tier manager. Python (FastAPI, SQLAlchemy) backend, React frontend, and a host agent (`modelharbor-agent`) on each machine that holds model files.

- **Owns**: the registry and lock (which artifacts exist, at which commit, with which files and sha256), every copy of every model file on every storage tier, the transfers between tiers, the guards on removing files, and which drafts match an artifact. It does **not** own workloads, engine choice or engine profiles: Berth does ([docs/design.md](docs/design.md), "Who owns what").
- **How it works**: the policy engine only proposes; agents run approved transfer jobs where the bytes are. An agent only connects out to the service (job poll 10 s, engine poll 15 s, ping 30 s). The service never connects in to an agent.
- **Its decision about Berth**: `docs/adr/0006-serving-moves-to-a-front-door.md`. `docs/adr/0007-the-front-door-owns-workloads.md` (2026-12-21) changes it: workloads, engine choice and engine profiles are Berth's, and the hooks work by alias. Its glossary (`CONTEXT.md`) defines Front door, Engine, Engine instance, Engine profile, Resident, Workload and In use; keep the two glossaries in step.
- **What it must build for Berth** (changes in that repository, not this one). Built there on 2026-12-21 to the current contract. Since 2026-12-23 it can also ask Berth to unload a model that is loaded, for an action the user started (its issue 267). Berth's four hooks were run against its code on Windows, inventory and prepare also with its agent on the inference host, and all of it on macOS with real engines on 2026-12-25. Since 2026-12-23 its state adapter tells loads apart by `id`, as the contract asks, and it leaves the rescan of an oMLX behind Berth to Berth. It also stops answering `ready` before it reads state for a removal or an update, and has Berth release the alias before the files change (its issue 276; [docs/hook-contract.md](docs/hook-contract.md), "Protecting files in use"):
  - Inventory and prepare hooks in the host agent, over loopback, by alias, with every matching draft listed.
  - Prepare as a move request from a new requester kind, the front door, starting automatic. A retired artifact is refused.
  - A state adapter that reads Berth, feeding the in-use guard and the idle rule from Berth's workloads and loads, with a fresh read before files are removed; a release request, sent just before files change, and later to unload a loaded model for an action the user started.
- **What it has built for Berth since then**: it keeps a model in the inventory while an update of it waits or runs, and says in prepare's answer, with `waits_for_unload`, that it waits only for an unload ([its issue 368](https://github.com/cmacnichol/ModelHarbor/issues/368), since its `1.0.0rc2`). Its inventory gives each model's `context_length` where it knows it ([its issue 449](https://github.com/cmacnichol/ModelHarbor/issues/449), since its `1.0.0rc6`). Berth's part of both is built, and neither has run between the two.
- **What it already has that the hooks reuse**: the make-ready flow behind `modelharbor-agent ready <alias> -- <command>` (`backend/src/modelharbor/agent/ready.py`), a loopback listener (`agent/listener.py`), read-only engine adapters for oMLX, LM Studio, llama-swap and `llama-server` (`agent/engines/adapters.py`), the in-use logic (`tiers/state.py`), and draft matching from dependency links. Its old `workload` table is no longer made or read.
- **Rules there that bind the hooks**: model files are moved only by agents running approved transfer jobs; no request handler copies or deletes weights; nothing a language model outputs approves an action. Berth's prepare call is a request, and the catalog decides.
- Engines read models only from the serving tier: its library folder, `<tier root>/models/hf/<owner>/<repo>`, or, for an MLX build that oMLX would not find there, a folder of links to it, `<tier root>/models/mlx-views/<name>`. The paths prepare returns point there.

### The provisioning repo

Private. It provisions the inference host: accounts, service definitions, firewall rules, engine installs and their configuration. Its name and location are in `CONTEXT.local.md`.

- **Owns**: which engines are installed and how each is started, their ports, the service manager entries, key and secret locations, the firewall rule for clients, and acceptance tests for the host. Berth's host config (`berth.yml`) and service definition are installed from there.
- **Decisions there that bind Berth**:
  - One owner per process. This is why Berth attaches to a multi-model engine the service manager keeps running, and owns the instances of a one-model engine itself.
  - Berth is the front door and owns workloads (its ADR 0014, 2026-12-23, which replaces ADR 0013). The host config declares what is allowed.
  - Operators cannot supply executable commands. This is why the host config names the programs, and why an engine profile may not give the options that run commands ([docs/configuration.md](docs/configuration.md), "Engine options").
  - Engine choice order: workload override, then model preference, then host default. Berth applies this order.
  - Inference must survive a catalog outage.
- **What changes there for Berth**: Berth is installed as a service, with `llama-server` and `mlx-serve`, on a port of its own. **Still to come there**: `v1.0.0rc4`, oMLX on loopback behind Berth (clients call it directly until then), and Berth on llama-swap's planned client port, with the clients and the LLM gateway moved to it. Do not edit that repository without the owner's go-ahead.

### How a request crosses the three

Client → LLM gateway (another host; routing, client keys, cloud providers) → Berth (this repository; one per inference host) → engine. With the catalog model source, Berth asks ModelHarbor's agent on the same host for inventory and prepare, and the agent reads Berth's state. The provisioning repo installs and configures all of it. Embeddings and rerank clients may call Berth directly.

## This repo is public

- Tracked files use placeholders: `*.example.lan` hostnames, `192.0.2.0/24` addresses (RFC 5737), `<service-user>`-style tokens, and generic role names (inference host, gateway host, LLM gateway, catalog, provisioning repo).
- Real hostnames, addresses, account names, key locations and the provisioning repo's name live only in gitignored files: `CONTEXT.local.md`, `config/berth.yml`, other `*.local.md` files and `local/`. On a fresh clone these do not exist; ask the owner.
- When you learn a new private fact, add it to `CONTEXT.local.md` and only the generic concept to tracked files.
- GitHub issues are public too. Before committing, search the diff for the real values listed in `CONTEXT.local.md`.

## Guardrails

- **Berth never opens, writes, moves or deletes a model file.** It passes paths to an engine: the catalog's, or those of models the user registered. With the local model source it may list names and read sizes inside the model folders in the settings, and nowhere else.
- **Berth runs without a catalog.** Nothing outside the catalog model source may need one.
- **The UI uses only the management API**, and engine commands and the paths of programs are never shown or edited in either. An engine there names a program of the host config's list, and nobody can start another one with the admin key. The address of an oMLX is a setting, and has to be a loopback one. Keys can be set and removed there, and neither a key nor the path of a key file is ever shown. The admin key is not among them.
- **No free-text engine arguments**, but in the custom options file, which only somebody with access to the host can write (owner, issue 145). Berth reads it, never writes it, shows the names in it and never a value, and refuses nothing in it. **Custom options are not supported**, and every text about them says so. An engine profile holds named settings from the fixed list for its engine kind, and also `options`: engine options by name, each with one value. Each engine type has a support profile (`mlx-serve` in `src/berth/mlx_serve.py`, `llama-server` in `src/berth/llama_server.py`, oMLX in `src/berth/omlx_options.py`, Basalt in `src/berth/basalt.py`, Splash in `src/berth/splash.py`) and takes those in it and no others; `mlx-serve`, `llama-server`, Basalt and Splash also for the engine as a whole. Look at an engine's list again with each new version of it, and change the version it says it was made from.
- **A request for a loaded model calls no hook.** The catalog being down must not stop a loaded model from answering.
- **Never evict a model with a request in flight, or a resident model.**
- **Berth does not store or log request and response bodies.** Engines have rules of their own, and oMLX writes some of them to disk by default ([docs/configuration.md](docs/configuration.md), "What engines keep of requests"). Only the `model` field of a request is read or changed, and only that field of an answer is changed. Of an answer Berth also reads the token counts (`usage`, `timings`) and whether it is an error (`error`, `type`), and keeps nothing else of it ([docs/design.md](docs/design.md), "Usage totals"). The converter keeps finished videos as files for a set time, and is the only part that does; it writes no prompt anywhere. Two exceptions for requests. In one for speech on CrispASR Berth reads `voice`, and refuses what could lead out of the voice folder; it never opens, writes or deletes a recording there, and logs no name of one. And in a request for images, video, speech or transcription Berth looks at every name, and refuses one that names adapter files ([docs/design.md](docs/design.md), "Images on `mlx-serve`").
- **Secrets** come from files or environment variables, never command-line arguments or committed files.
- **Ask before changing a real inference host**: its services, firewall, engine configuration or LLM gateway. Reading state is fine. Build and test against a local `llama-server` or a fake engine first.
- **Commit** only when the user asks.

## Conventions

- Python 3.12+, typed, `ruff` clean. The memory and eviction logic stays pure (no I/O) so it is fully unit-tested.
- Before reporting a change as done: `uv run pytest`, `uv run ruff check` and `uv run ruff format --check`.
- GitHub runs the same for each pull request and on `main`, on macOS, Linux and Windows, and installs the built package alone (`.github/workflows/ci.yml`). On each system the tests run in three parts at once, each on a computer of its own (`uv run pytest --part 1/3`). It uses fake engines only, so it replaces no check with a real one. Changes reach `main` through a pull request on which macOS and Linux have passed (owner, 2026-12-27).
- A change that users notice goes into [CHANGELOG.md](CHANGELOG.md) too: what is new, which host configs need a change, and what to do before going back. The version is in `pyproject.toml`, `uv.lock` and `src/berth/__init__.py`. **The owner tags and publishes a release.** Its wheel and `requirements.txt` are attached to the GitHub release.
- Security problems are reported as public issues ([SECURITY.md](SECURITY.md)).
- Update [docs/plan.md](docs/plan.md) in the same change when a step finishes or a fact is confirmed.
- LF line endings (`.gitattributes`).
- Docs: one fact, one place. Update the owner of a fact rather than repeating it.

## Agent skills

### Issue tracker

GitHub Issues in `cmacnichol/Berth`, through the `gh` CLI. Issues are public, so use placeholders, never real values. See [docs/agents/issue-tracker.md](docs/agents/issue-tracker.md).

### Triage labels

The five default labels: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See [docs/agents/triage-labels.md](docs/agents/triage-labels.md).

### Domain docs

Single context: root `CONTEXT.md` and the decisions in `docs/design.md`. See [docs/agents/domain.md](docs/agents/domain.md).

### Installed skills

Skills are stored in `.agents/skills/` and copied to `.claude/skills/`. Before adding, changing or updating one, read [docs/agents/skills.md](docs/agents/skills.md).

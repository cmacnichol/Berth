# Changelog

What each release of Berth does, for the people who run it. [CONTEXT.md](CONTEXT.md) defines the terms. The reasons are in [docs/design.md](docs/design.md), and every change by date is in [docs/plan.md](docs/plan.md), "What changed".

## 1.0.0rc1 (not released yet)

The candidate for 1.0, the first release. It runs in a pilot with one real client first, and 1.0.0 follows when that has passed.

Berth is for one host that runs local models. Clients ask for a model by name on one address. Berth loads it, holds the request until it can be answered, and keeps the loaded models inside a memory budget.

### Serve models by name

- **One OpenAI-compatible address** for chat, completions, responses, embeddings, rerank and images ([docs/http-api.md](docs/http-api.md)). A request for a model that is not loaded waits up to 120 s, or as long as you set, and then gets a `503` with the reason.
- **Three engines side by side.** Berth starts and stops `llama-server` for GGUF models and `mlx-serve` for MLX models, one process for each loaded model. It attaches to an oMLX that your service manager keeps running, and loads and unloads models inside it.
- **Workloads**: stable names for clients. Point one at another model, engine or profile, and no client has to change. A model can also be asked for by its alias.
- **Engine profiles**: context length, requests in parallel, idle unload time and more, for a workload or as a model's default. `options` gives `llama-server` and oMLX nearly any option of their own, except a list that Berth blocks, and `mlx-serve` those that Berth offers for it.
- **Names that need the same load share it.** On oMLX that includes names that differ only in request settings, such as `temperature`.
- **Draft models** on all three engines. When the engine does not use the draft, the load fails with the reason and is not served without it.

### Keep the host inside its memory

- One memory budget for all engines. oMLX has a fixed part of it, or shares it up to a maximum.
- When room is needed, the idle model that was used longest ago goes first. A busy one gets no new requests after 30 s and goes when its answers are done. **A resident model and one with a request in flight are never unloaded for room.**
- An idle model is unloaded after 15 minutes, or as you set it for the workload.
- With `memory.keep_free_gb`, a load also waits while the host itself has too little free memory, whatever the budget says.
- On a Mac, Berth warns when the budget is above what the GPU may use.

### See and control it

- **A web UI** and a management API, both with the admin key: edit models and workloads while Berth runs, load, unload and reload a model, stop a running request, and export and import everything for a backup.
- **State** shows each load with its times, its running requests, and the memory it has reserved and really takes. It also has the last 50 events with their reasons, and the versions of the engines.
- **Measure** how fast a name answers, and see the last result of each name in one table.
- **Reserve the host** for a program that needs it to itself for a while. Other requests get a `503` at once.
- **Client names.** Each inference key can have the name of its client behind it, and the log says from which client a request came.
- **Usage totals.** Berth keeps hourly totals of requests, failures, tokens and times by client, workload and model, and gives them with `GET /api/v1/usage`. They are in `usage.sqlite3` in `data_dir` for 400 days, or as `usage_keep_days` says. `0` turns them off.
- **The log** has each load, and each request that failed with the reason. With `log_level: debug` it has every request. It never has a prompt, an answer or a key.

### Use it with a catalog, or without

- **Without one**, you put the model files on disk and register them.
- **With [ModelHarbor](https://github.com/cmacnichol/ModelHarbor)**, Berth takes the models from it, and has it bring the files of a model to the serving tier before a load. ModelHarbor reads from Berth which files are in use, and can ask it to unload a model.
- A loaded model needs no catalog. While the catalog is away, models on the serving tier can still be loaded, except one whose files were about to change.

### Install it

- One package for macOS, Linux and Windows, with the web UI in it, attached to the GitHub release. It needs Python 3.12 or later. It is not on PyPI, where `berth` is an unrelated project. The steps, and service examples for launchd and systemd, are in [docs/configuration.md](docs/configuration.md).
- `berth check` finds mistakes in your files before you start or update Berth.
- After a crash, the next start stops the engines that were left running.

### Coming from an earlier build

Every build before this one says version `0.0.1`, so go by the date of its commit. A host config without `mlx-serve` that a build from 2026-12-26 accepts needs no change.

| Your build is from | It concerns | What to do |
|---|---|---|
| 2026-12-27 or earlier | Each `mlx-serve` engine | **Required: Berth does not start without it.** Replace `command` by `program`, the path alone, and `options` with what else the command set ([The `mlx-serve` support profile](docs/configuration.md#the-mlx-serve-support-profile)). Models and workloads with an option that is not in the list are unavailable: `berth check` names them |
| 2026-12-23 or earlier | Each `llama-server` engine | **Required: Berth does not start without it.** Give `command` the option `--cache-ram` with a number of MiB. Berth adds it to the size of each chat load, so check that your models still fit the budget ([The prompt cache of `llama-server`](docs/configuration.md#the-prompt-cache-of-llama-server)) |
| 2026-12-23 or earlier | With the catalog: models for which nothing in Berth names an engine | Berth now follows the engine type that was set to Works in the catalog, before `default_engine`. A model that the catalog lists only for engine types Berth cannot run is unavailable. To decide it yourself, name the engine in the workload or the model default |
| 2026-12-24 or earlier | The same models | Berth no longer takes an engine or a draft of a type that was set to Does not work in the catalog. Name it in Berth if you want it all the same |
| 2026-12-24 or earlier | An `mlx-serve` engine without `tasks` | It is now for embeddings too. With the catalog, a model for embeddings moves to it from `default_engine` when `mlx-serve` was set to Works for the model there. `tasks: [chat]` keeps it as it was |
| 2026-12-24 or earlier | A systemd service copied from the example | Add `LimitCORE=1`. Without it, a crash can leave Berth's memory on the disk, with keys and requests in it |
| 2026-12-25 or earlier | An `mlx-serve` engine with the numbers of the example | They are measured now: `overhead_factor: 1.1` and `overhead_gb: 5`, in place of 1.2 and 4, which were too low for one of the models that were measured |
| 2026-12-25 or earlier | `llama-server` behind the LLM gateway | Add `--sse-ping-interval 10` to `command`. Otherwise the gateway can end a stream while a long prompt is read |
| 2026-12-26 or earlier | A script that reads the log | Lines about a request to a model now have `from client <name>` after the model |
| 2026-12-26 or earlier | An inference key that begins with `client=` | Replace it: Berth does not start with it |

### Before you go back to an earlier build

Follow [Go back](docs/configuration.md#go-back). What an earlier build does with what this one leaves:

- **Client names**: a build from 2026-12-26 or earlier does not start while `inference_file` has any, and its `berth check` does not say so. Take the names out first.
- **Settings it does not know**: it does not start, and its `berth check` names them. Take `usage_keep_days` out of the host config if it is there. For a build from 2026-12-24 or earlier these can also be `log_level`, `memory.keep_free_gb`, `memory_max_gb`, `tasks` and `options`.
- **Usage totals**: `usage.sqlite3` stays where it is, and nothing is counted meanwhile.
- **oMLX**: profiles named `berth-…` can stay in oMLX, because a build from 2026-12-26 or earlier does not know them. They do no harm, and you can delete them on oMLX's page. A build that does not know `options` does not put back the settings that Berth has saved there for a model.

### Not checked with a real engine

Berth has run on macOS with `llama-server` 1.2.0 (build 13368), `mlx-serve` 26.12.6 and oMLX 0.8.9, also beside each other and with ModelHarbor, and on Windows and Linux with `llama-server`. **What follows is in this release, but has only been checked with the stand-ins of the tests.** The details are in [docs/plan.md](docs/plan.md), "Unverified".

- **Images on `mlx-serve`, all of it.** This is the largest part. Nobody has made or changed a picture through Berth yet. Not known are the memory it takes (the `overhead_gb` in the example is a guess) and how long a picture takes. Which fields of a request the engine follows was only read in its source. The checks come after 1.0 ([issue 69](https://github.com/cmacnichol/Berth/issues/69), [issue 73](https://github.com/cmacnichol/Berth/issues/73)).
- **The recent events over a longer time**, and what oMLX leaves in them while it is only busy ([issue 147](https://github.com/cmacnichol/Berth/issues/147)).
- **The State page beside real engines**: the running requests with their last output, and the time until an idle model is unloaded. The values it shows were right.
- **The warning about the GPU limit on the State page.** Berth has read the right limit on a Mac, and `berth check` has warned there. Whether the limit counts for all programs together or for each by itself is not known.
- **Client names.**
- **Some drafts**: MTP, DFlash and Eagle3 drafts on `llama-server`, and on `mlx-serve` DFlash drafts and any draft for a mixture-of-experts model.
- **Rerank on oMLX.** With `llama-server`, rerank and inputs over 2048 tokens have run on Windows, and not on macOS or Linux.
- **A request during an update of its model**, with a real ModelHarbor. Berth holds it when ModelHarbor is from 2026-12-26 or later. When two workloads use the model with other load settings, Berth can unload the older revision for the second one. That has no effect until ModelHarbor supports it ([its issue 368](https://github.com/cmacnichol/ModelHarbor/issues/368)).

Not tried either: on macOS a start at boot, the steps that install the package as a service, and the web UI in Safari itself. On any system, signing in through a real reverse proxy with HTTPS.

### Known limits

- **A load's size is an estimate from its files.** A long context and long prompts in parallel can take more than Berth reserves. On `llama-server`, embeddings and rerank with a long context take many times the size of a small model. Give such a model a `memory_gb`. The State page shows what each load really takes.
- On macOS, the free memory that the system reports can stay too low after a `llama-server` has ended. `memory.keep_free_gb` then holds loads back without need.
- **oMLX writes requests to `/v1/responses` and their answers to disk by default**, and has no setting against it ([What engines keep of requests](docs/configuration.md#what-engines-keep-of-requests)).
- Through an LLM gateway, `Retry-After` and Berth's reason for a `503` may not reach the client. The one that was tried drops both. On a route with a fallback it asks that after any error, also when you have stopped the request in Berth.
- Anthropic's Messages API is not supported, there are no metrics for Prometheus, and a workload has no second model to fall back to.
- Windows is for development and tests. Berth is not supported as a Windows service.
- The web UI has not been tried with a screen reader.

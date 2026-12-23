# Berth plan

The source of truth for what is built, what is next and what is unverified. Decisions and their reasons are in [design.md](design.md).

## Build order

Each step is usable alone.

| Step | What | State |
|---|---|---|
| 1 | Front door with the local model source and `llama-server` only, its models and workloads read from a hand-written file: listen, check the key, read `model`, start an instance, hold, forward and stream, queue, idle unload, evict inside the memory budget, `/v1/models`, state. Embeddings and rerank pass through | Built and tested on Windows: `berth serve` answers as [http-api.md](http-api.md) says, and [smoke-test.md](smoke-test.md) checks it by hand. Run on macOS on 2026-12-22 (issue 28): the tests with a real `llama-server`, the smoke test, `SIGTERM` and launchd. What is left there is under "Unverified" |
| 2 | Management API and a small web UI: register models, edit workloads and model defaults, export and import, state, manual unload. See [design.md](design.md), "Workloads, the management API and the UI" | Built and tested on Windows with a fake engine; the UI in one Chromium browser. Run on macOS on 2026-12-22 with a real `llama-server` and oMLX, the UI in Playwright's Chromium, Firefox and WebKit (issue 28) |
| 3 | oMLX: attach, load and unload through its API, with its memory pool inside the shared budget. Select the draft at runtime for the requested engine profile and handle reloads when switching settings | Built, with drafting (issue 1). Without drafting, [omlx-check.md](omlx-check.md) passed on the Mac on 2026-12-22 with oMLX 0.8.8, except two steps that were not run (issue 28). Its drafting steps passed there on the same day with a DFlash draft, except a draft that cannot be loaded, which was not run |
| 4 | The catalog model source: inventory and prepare against ModelHarbor's host agent, inventory kept on disk for outages, state with workloads, release. See the [hook contract](hook-contract.md) | **Inventory and prepare are built** (issue 7) and tested on Windows with a fake catalog, and once with ModelHarbor's own code on temporary data ([design.md](design.md), "The catalog source"). State and release are not (issue 8). `source: catalog` is not for real use before that: the catalog cannot see yet which files Berth uses |
| 5 | Sync workload names from Berth to the LLM gateway on the user's click. Until then they are added there by hand | Not started |
| 6 | Hosts view: one Berth's UI manages the Berths of other inference hosts. Not before there is a second host | Not started |

Before oMLX is used through Berth on the inference host, the provisioning repo has to change, with the owner's go-ahead: oMLX moves to loopback with the settings in [configuration.md](configuration.md), "Setting up oMLX", and its model folder becomes one of Berth's; its main key is put where Berth's account can read it; the LLM gateway stops calling oMLX directly, because Berth unloads what others load; for drafting, oMLX is 0.8.8 or newer, where the provisioning record names 0.8.5, and the drafts are in its model folder; and the service manager gives Berth more than 40 s to stop.

Steps 3 and 4 do not depend on each other. oMLX comes first because one memory budget across `llama-server` and oMLX is what other projects lack, so it is what makes Berth worth running alone.

**The first use on the real inference host comes after step 4.** The hook listener runs only with the catalog model source, so before that ModelHarbor cannot see which files Berth uses and could remove them. Until then, only approved tests run there, on model files ModelHarbor does not manage.

## Unverified

Everything that touches an engine, a catalog or the inference host, except what [design.md](design.md) lists under "Transport" and "What `llama-server` does", and `berth serve` with the local model source on Windows and macOS. In particular, taken from documentation and source reading only, not from a run:

- oMLX beyond one run of [omlx-check.md](omlx-check.md), with its drafting steps: rerank, a load that its memory guard stops, a model that needs the compatibility tokenizer, a load that fails, and a model folder that is a link. What was read and seen is in [design.md](design.md), "What oMLX does".
- On macOS (issue 28): a start at boot. All was tested on Windows, except what issue 30 lists; on Linux (issue 29) only the configuration checks, the transport and the launcher, with the fake engines, and not `berth serve`.
- Rerank with a real rerank model, on any platform.
- The management API and web UI on Linux (issue 29), the UI in Safari itself (its engine was tried, with Playwright's WebKit) and with a screen reader, and signing in through a real reverse proxy with HTTPS. Forwarded headers were tested with made-up ones on Windows.
- For step 3: two loads of one oMLX model that take turns, with a draft and without. `outdated` when a catalog revision changes. Both are built and have only run in tests ([design.md](design.md), "How the management API works").
- For step 4: ModelHarbor's agent on the inference host, and its MLX models in oMLX, with the rescan for a new one. ModelHarbor puts an MLX build that is one of several in a repository at `hf/<owner>/<repo>/<build>`, which by the source is a level deeper than oMLX looks (its issue 268); Berth would then report that oMLX does not find the model.
- Embeddings and rerank inputs over 2048 tokens. Berth raises `--batch-size` and `--ubatch-size` to the context length for them. The embedding model on the Mac was trained on 2048, and `llama-server` cuts the context to that.
- Whether the LLM gateway's 15-second limit counts the empty comment lines of `--sse-ping-interval`. If it does not, a long prompt on `llama-server` can exceed it.
- Drafting on `llama-server` with an MTP, DFlash or Eagle3 draft. An ordinary smaller model was tried on Windows, and one that does not fit. By its source an Eagle3 draft is not recognised, so Berth would try it as an ordinary one and refuse it if the engine does not use it.
- The overhead factor per engine: how much memory a model uses beyond its file size, with its context. On oMLX a small embedding model used more than its estimate (issue 37).
- The LLM gateway's timeouts against the hold limit, and what it does with a `503` and `Retry-After` ([design.md](design.md), "What the LLM gateway does with Berth's answers").
- That the settings Berth asks for do keep oMLX from acting beside it. That the catalog agent's own rescan of oMLX (its issue 242) waits until oMLX is empty ([design.md](design.md), "Engines that manage themselves").
- Drafting on oMLX with a VLM MTP draft, and that `drafter_error` is as its source says when a draft is left out. How much memory a draft takes in long answers; a DFlash draft took no more than its files in short ones.

## Open questions

- Where step 5 keeps the LLM gateway's admin key, and whether the sync belongs in Berth once several hosts offer the same workload name.
- How ModelHarbor describes more than one serving tier, one per inference host (its issue 134). Needed before a second host uses it.
- Measured memory in place of the declared estimate.
- Whether a workload may name a second artifact to fall back to while the first is made ready.
- LM Studio and other engines.

## What changed

| Date | Change |
|---|---|
| 2026-12-22 | The web UI run in a browser on macOS (issue 28), against a real oMLX and `llama-server`: the steps of [smoke-test.md](smoke-test.md), the file chooser, an edit by someone else, export and import, a Berth that does not answer, dark and narrow. All passed in Playwright's Chromium 161, Firefox 162 and WebKit 27.2. An automatic accessibility check found one thing: the Workloads and Models pages go from the first heading level to the third. Drafting on oMLX run with a real DFlash draft: [design.md](design.md), "What oMLX does". |
| 2026-12-22 | The owner decided that Berth may empty oMLX so that it finds a model the catalog has put there: [design.md](design.md), "Engines that manage themselves", "Rescans". Not with the local model source, and never a resident model. |
| 2026-12-22 | The catalog model source built (issue 7): inventory with the last one kept on disk, and prepare before each load. The choices are in [design.md](design.md), "The catalog source". `source: catalog` is no longer refused. A load has a new phase, `preparing`, and state has `catalog`. The [hook contract](hook-contract.md) now says what Berth does with other roles and formats, unknown sizes, paths, an alias that has moved, and a catalog that goes away during a copy. |
| 2026-12-22 | First run on macOS (issue 28), on Apple silicon with Homebrew's `llama-server` 1.2.0 and oMLX 0.8.8, before drafting was merged: the whole test suite, the tests with a real `llama-server`, the smoke test, `SIGTERM`, a temporary LaunchAgent, and the oMLX check. What was seen is in [design.md](design.md), "What `llama-server` does" and "What oMLX does", and the launchd timeout in [configuration.md](configuration.md). Issues 33 to 38 hold what was found. Fixed since: engines are always sent `application/json` (issue 33), a slow unload on oMLX is one warning (issue 35), there is a launchd service to copy (issue 38), and a context that `llama-server` cuts is reported (issue 34). The tests with a real `llama-server` passed there again with drafting merged, `test_drafts` included. |
| 2026-12-22 | Drafting built (issue 1), on `llama-server` and oMLX. A load whose engine does not use its draft now fails. The owner decided that Berth may change four draft settings of a model in oMLX, which need oMLX 0.8.8 or newer: [design.md](design.md), "Drafting on oMLX". `--model-draft` alone turned out not to be enough for an ordinary draft on `llama-server`. Saving an entry writes in the model's only draft, drafting is for chat only, and the command template may no longer name a draft. Berth now reads oMLX's models from `GET /admin/api/models`, and a model with SpecPrefill on in oMLX is not loaded. |
| 2026-12-22 | oMLX built (issue 10), without drafting: attach, load, unload, its pool, one model at a time in one set of load settings, models that others load or unload, and an engine that is away. The choices, and what its source says, are in [design.md](design.md), "Engines that manage themselves". New in the host config: `admin_key_env`, and `start_timeout_s` for `omlx`. State has `engines`. Berth unloads models from oMLX that it did not load. |
| 2026-12-22 | Web UI built (second part of issue 16), in plain files without a build step. The choices made are in [design.md](design.md), "How the web UI works". `GET host` also gives the default of each setting, for the forms. |
| 2026-12-22 | Management API built (first part of issue 16): entries with versions, export and import, reload and cancel, listing model files, and browser sessions. The choices made are in [design.md](design.md), "How the management API works". `workloads.json` is now written by Berth while it runs. |
| 2026-12-22 | `berth serve` built (issue 6): the inference endpoints, `/v1/models`, operator state and unload, keys and an orderly stop. What the design had left to step 1 is settled in [design.md](design.md), "How Berth answers". Fixed on the way: a request dropped after its engine had died left an error in the log, and a failed start logged the model's folder. |
| 2026-12-22 | Scheduling built (issue 4): shared loads, admission, eviction, draining, queues, idle unload, resident models, unload and reload by hand. The choices made are in [design.md](design.md), "How loads are scheduled". |
| 2026-12-22 | Launcher built (issue 5): Berth starts, watches and stops `llama-server`, and cleans up after a crash. The command template may no longer contain `--kv-unified`, `--api-key-file`, `--no-slots`, `--log-file` or `--log-prompts-dir`. |
| 2026-12-22 | Decided: the place of a dropped request that was not streamed stays taken until the engine has stopped working on it. |
| 2026-12-22 | Transport chosen and proved (issue 3): `aiohttp` for both sides, with the checks and what `llama-server` was seen to do in [design.md](design.md). |
| 2026-12-22 | `berth check` built (issue 2): the host config, `workloads.json`, engine profiles, memory fit and the `llama-server` command line, described in [configuration.md](configuration.md). An engine now has a `type` in place of `kind`. |
| 2026-12-22 | Design session on serving behaviour: load settings and shared loads, `memory_gb`, the `task` setting, draining a busy model, resident models load at start and are reloaded by hand, context length per request with a default and a maximum, saves that cannot run are refused, browsers through a reverse proxy, rewriting the `model` field, one JSON file for workloads, the management API on the client address, and no use on the real host before step 4. State in the [hook contract](hook-contract.md) gives each load an `id` and `names`; ModelHarbor's adapter has to follow. |
| 2026-12-21 | [Hook contract](hook-contract.md): defined what counts as the catalog not answering (its agent sends `502` while its service is down) and the engine type names. The example config calls the catalog's agent on port 8770, as ModelHarbor's example does; 8766 is the default port of ModelHarbor's MCP server. |
| 2026-12-21 | Berth owns workloads, engine choice and engine profiles, with a management API and a small web UI, and runs without a catalog. ModelHarbor becomes an optional model source. The [hook contract](hook-contract.md) now works by alias: inventory lists models and matching drafts, prepare takes an alias and a draft, state reports workloads. New build order: the editor is step 2, the catalog moves to step 4, the hosts view is step 6. Reasons and rejected options are in [design.md](design.md). |
| 2026-12-21 | The engine profile setting is named `drafting` in the design, glossary and example config, as in the hook contract, and is allowed for oMLX. State gained a `loading` list, and release is refused while a model is loading. |
| 2026-12-19 | Defined draft ownership and profile-scoped readiness in the [hook contract](hook-contract.md). ModelHarbor matches and prepares the draft, and Berth selects it when loading a profile that enables drafting. |
| 2026-12-19 | After an independent read of the repository: clarified which engine is chosen and by whom, shared loads, the memory pool, loading while the catalog is down (paths in the inventory), the separate hook listener and its token, and self-managing engines. Added "Step 1 settles". |
| 2026-12-19 | Research from the design session and ModelHarbor's earlier serving design copied into [research/](research/). `AGENTS.md` now describes the two related repositories. |
| 2026-12-19 | Repository created with the design, the draft hook contract and a Python skeleton. |

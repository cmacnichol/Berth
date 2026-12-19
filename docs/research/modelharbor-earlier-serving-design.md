# ModelHarbor's earlier serving design, and its engine research

Copied on 2026-12-19 from ModelHarbor's `docs/host-agent.md` as it stood before the front door decision. It is superseded as a design, but it holds what was tested and researched: how a request can reach an agent, the llama-swap checks (Windows and macOS), the make-ready command that Berth's prepare hook reuses, LM Studio on macOS, oMLX on macOS (its admin API, reload and model identification), and the first sketch of a proxy in the agent. "Step 10" and similar refer to steps in that ModelHarbor document, and issue numbers are ModelHarbor's. Where it differs from Berth's design, the design wins: for example the loopback listener described here takes no credential, while Berth's hook contract uses a token.

## The earlier long-term goal: the agent answers model requests

Not scheduled. Decided 2026-12-11: the agent may listen for requests on its own machine. It answers a request for a model, moves the model to the serving tier if it is not there, and starts the engine if the engine cannot load the model itself.

How it would work with what the steps above build:

1. **Ask.** The agent listens on the network (decided 2026-12-11: the LLM gateway is on another host), and answers two things: which models can be served (`GET /v1/models`: every artifact with a verified copy on a tier this agent reaches, marked ready or not), and a request that names a model. `modelharbor-agent load <alias or workload> [--engine <name>] [--wait]` asks the same from a script.
2. **Decide.** The agent passes the request to the service as a move request with source `agent` (the entry point exists: `POST /api/moves`). The service decides, by the mode the user set for agent requests, whether it runs at once or waits for approval. A request for an artifact assigned to the archive tier is refused: a retired artifact comes back only when the user reassigns it (decided 2026-12-11).
3. **Copy.** If the serving tier has no verified copy, its agent claims the copy from the nearest verified one, dependencies included, under the usual guards (budget, in use, transferring).
4. **Start, only where needed.** By the engine's `loads` setting (step 10):
   - `itself`: nothing more. The engine loads the model on the request that follows.
   - `at-start`: the service gives the agent an **engine job**: write the engine profile and restart the engine's own service through the service manager, which the agent's account must be allowed to do.
5. **Answer.** Step 10 reports the model loaded or the engine serving it; the request is done. A caller never waits on an open connection for a 50 GB copy: it is told the model is being made ready, with a request id, and asks again.

What must exist first: steps 1 to 5 and 10, and the plan's "Applying workload and engine-profile changes".

Decided:

- **The agent may listen, on the network as well as on its own machine,** for these requests. The service still never connects in to an agent, and file jobs still arrive only by the agent asking for them.
- **Starting an engine is a setting per engine** on the Agents page: off, propose or automatic. It is separate from the approval of the copy. An engine that loads models itself needs no start and so no approval of one. A start is refused while the engine reports a busy slot, since it stops what the engine was serving. A request that came from a model (an MCP client) still waits for the user.
- **A retired artifact is refused**, as above.
- **llama-swap is adopted** for engines started by a command (`llama-server`, and others that start the same way). The check passed on Windows; macOS and Linux are checked on the hosts.
- **LM Studio on Windows is out of scope** until our own small proxy is built: llama-swap cannot hold a request in front of it, and nothing else is planned for it there. Monitoring it (step 10) is not affected.

### How a request reaches the agent (investigated 2026-12-11)

Nothing here was run; the sources are each tool's documentation. Decided 2026-12-11: llama-swap goes in the path for engines started by a command and calls ModelHarbor through its start command. A small proxy of our own is built later, only for what llama-swap cannot do.

| Way | What it is | Can it hold the request and pass it on? | Verdict |
|---|---|---|---|
| Listen beside the traffic | The agent watches the engine's log or the network without being in the path | No. It sees a request only after the engine has refused it; the first caller always gets an error | Not for this. It is already the usage signal of step 11 |
| **Agent in the path** | The agent listens on the network in front of an engine and forwards to it (a reverse proxy, the "man in the middle") | Yes | The fallback if an existing product will not do; design at the end |
| An existing swap proxy | [llama-swap](https://github.com/mostlygeek/llama-swap/wiki/Configuration) sits in front of `llama-server` processes, starts the one a request names from a per-model `cmd`, and makes requests wait until its health check passes | Yes, for engines started by a command | Recommended first choice; see the next section |
| A hook in the LLM gateway | The gateway asks ModelHarbor to make the model ready before it routes. [LiteLLM](https://docs.litellm.ai/docs/proxy/call_hooks) has a pre-call hook for this kind of thing | Yes, at the gateway | Depends on the gateway in use having such a hook, and is a change to shared infrastructure. Useful as a complement, see "Fallback" below |
| The engine does it | LM Studio loads a model when a request names it ([JIT loading](https://lmstudio.ai/docs/app/api/ttl-and-auto-evict)); `llama-server` in router mode does the same | Yes, for loading | Use it wherever it exists (`loads: itself`). It does not cover a model that is not on the serving tier |

No engine and no swap proxy moves a model between tiers, so something of ours has to be asked before the engine is.

### Existing products as the man in the middle (investigated 2026-12-11)

Read from each product's documentation, then llama-swap was run (results below); LiteLLM was not run. "Not documented" means the pages read do not say.

**llama-swap** ([README](https://github.com/mostlygeek/llama-swap), [configuration](https://github.com/mostlygeek/llama-swap/wiki/Configuration))

| Question | Finding |
|---|---|
| Is it in the path? | Yes. An OpenAI-compatible proxy that routes by the `model` field over chat, completions, responses, embeddings, rerank, audio and image paths, and streams answers through |
| Does it hold a request while a model starts? | The docs say all requests wait until the model's `checkEndpoint` is ready or fails. `healthCheckTimeout` defaults to 120 s, minimum 15, no maximum given. On a timeout the caller gets a `500` (check below) |
| Can it call our service? | Not by a hook: the only hook is `on_startup` preload. The way in is the per-model `cmd`, the command line it runs to start a model. A wrapper there can ask ModelHarbor for the model first and start the engine after. A wrapper is neither documented as supported nor forbidden |
| Can it front an engine it did not start (LM Studio)? | Not documented. Each model has a `proxy` address beside its `cmd`, so a `cmd` that only makes the model ready and then stays running, with `proxy` set to the engine's fixed port, was tried: requests pass, but it does not wait for the `cmd` (check below) |
| What it adds | Caller API keys, TLS, a listen address, `ttl` idle unload, groups that decide which models may run together, `/running` (what is loaded now), unload calls, logs. Binaries for Windows, Linux and macOS |
| What it takes over | It starts and stops the engine processes itself, so an engine it fronts is no longer its own service. Its model list is a config file, which would be written from the catalog; `-watch-config` reloads it, and whether a reload restarts running models is not documented |

**LiteLLM proxy** ([call hooks](https://docs.litellm.ai/docs/proxy/call_hooks), [reliability](https://docs.litellm.ai/docs/proxy/reliability))

| Question | Finding |
|---|---|
| Is it in the path? | Yes, as an LLM gateway: it sits where the LLM gateway sits, not on the inference host |
| Can it call our service? | Yes. `async_pre_call_hook` in a custom callback is async Python that runs before the call, sees the requested model in `data["model"]`, and may await an HTTP call, change the request, or raise an `HTTPException` to refuse it. Installed with `litellm_settings: callbacks:` in the open-source proxy |
| Can it hold a request? | The hook can wait. A time limit on a hook, and whether `request_timeout` covers it, are not documented |
| Does it start an engine? | No |
| Fallback while a model is made ready | `fallbacks` send a failed call to another model group after `num_retries`. Whether a refusal raised by the hook, or a `503` with `Retry-After` from the engine side, triggers them is not documented |

The LLM gateway in the homelab is not LiteLLM, and no hook was found in its documentation, so the LiteLLM way means adding or changing a gateway.

**Conclusion.** Neither has a ready-made "call a service first" setting, but llama-swap can do the whole job for engines started by a command, with one small piece of ours: the command it runs.

```yaml
# llama-swap config, written by the agent from the catalog
healthCheckTimeout: 1800          # long enough for a copy to the serving tier
models:
  coder-large:
    cmd: modelharbor-agent ready coder-large --port ${PORT} -- llama-server --port ${PORT} -m <serving tier>/hf/owner/repo/model.gguf
    env:
      - "MODELHARBOR_AGENT_CONFIG=/Library/Application Support/ModelHarbor/agent.yml"
    ttl: 600
```

`env:` names the `agent.yml` the agent daemon uses: `ready` reads the daemon's address (`ready_listen`) from it. Leave it out only when that file is at the system location (step 5, "Config file"). When `ready` cannot read it, it exits with code 2 before binding the port, and llama-swap reports only `upstream command exited prematurely` (seen in the macOS run, issue 94); `ready`'s reason is on its standard error, in llama-swap's log. `--daemon 127.0.0.1:<port>` in `cmd` is the other way to give the address.

`modelharbor-agent ready <alias> --port ${PORT} -- <command>` has the move requested (source `agent`, so the user's mode for agent requests applies), waits until the serving tier has a verified copy, then runs the command in its place. A model already there starts at once. A request for a retired artifact, or one the service refuses, makes the command exit and llama-swap reports the start failed. Built: see "Making a model ready for llama-swap" below.

What ModelHarbor then builds instead of a proxy:

- The `ready` command (built 2026-12-12, issue 75).
- Writing llama-swap's config from the catalog: one entry per artifact that has a verified copy on any tier the agent reaches and an engine that can serve it.
- An engine type `llama-swap` for step 10, reading `/running`.

What it gives up against our own proxy: the `503` with `Retry-After` while a copy runs (the caller waits up to `healthCheckTimeout`, or times out first and the copy carries on for the next request), exact per-request counts unless llama-swap's token metrics can be read (not documented), and the per-engine "may start" setting, since llama-swap starts whatever is asked for.

**Check run 2026-12-11** on Windows with llama-swap v280, in front of a stand-in engine (a small script that answers the health and chat calls) and a stand-in `ready` command that waits and then starts the engine. Not run: macOS and Linux, a real `llama-server`, a real LM Studio, caller API keys.

| Checked | Result |
|---|---|
| A wrapper as the start command | Works. A `ready` step of 5 s: the first request was held and answered after 5.5 s, the next in 3 ms, and a streamed answer came through in pieces. Stopping the model also stopped the engine the wrapper had started; nothing was left running |
| A start that takes minutes | Works. With `healthCheckTimeout: 200`, a 150 s start was held and answered `200` after 150.6 s |
| The start outlasts the timeout | The caller gets `500` with `health check timed out after 15s`, and the wrapper is stopped. A copy asked of the service would carry on, since the wrapper only waits for it |
| The wrapper refuses (exits) | The caller gets `500` with `upstream command exited prematurely` after 2 s |
| Config reload while a model runs | **The running model is stopped.** `-watch-config` checks the file every 2 s and a change of any kind unloaded what was running. `-config-dir` (extra config files) was not tried |
| An engine it did not start (the LM Studio case) | **Does not wait.** With `proxy` set to a fixed port, the request was passed on in 0.5 s, as soon as the engine's own health call answered, while the `ready` step still had 3 s to go. It cannot hold a request for a copy in front of an engine that is already running |
| Token counts | Readable. `GET /api/metrics/activity` lists each request with model, path, status, input and output tokens and duration, streamed answers included; `GET /api/metrics/stats` gives totals. Kept in memory, so the agent would read them on each poll |
| What is loaded | `GET /running` lists running models with their state; `GET /v1/models` gives a status for each model |

What this means:

- For engines started by a command, llama-swap does the job and the recommendation stands.
- Both failures reach the caller as a plain `500`, with no `Retry-After`. A gateway cannot tell "being made ready" from "broken" except by the message text.
- The config must not be rewritten on every catalog change, since a reload unloads what is running. Write it only when the set of servable models changes, and prefer a time when nothing is in flight (`/api/inflight` exists; not tried).
- For LM Studio and other engines that run on their own, llama-swap cannot make a request wait for a copy. There a request for a model that is not on the serving tier fails until the model is moved, unless our own proxy is built for that case.

### Making a model ready for llama-swap (built 2026-12-12, issue 75)

`modelharbor-agent ready` is the `cmd` llama-swap runs to start a model. It is a thin client of the agent daemon (`modelharbor-agent run --execute`) on loopback: it runs as the account llama-swap runs under (on the inference host the same service account as the agent; it works as another account too), never reads or sends the agent's token, and leaves the engine command's environment without `MODELHARBOR_AGENT_TOKEN` and `MODELHARBOR_AGENT_TOKEN_FILE`. The daemon holds the token and talks to the service. Neither `ready` nor the listener reads, copies or removes a model file: the copy is an ordinary transfer job, run by whichever agent the copy routes choose.

The llama-swap entry is the example in "Existing products as the man in the middle" above.

**The daemon's listener.** Off unless `ready_listen: 127.0.0.1:<port>` is set in `agent.yml` (`deploy/agent/agent.example.yml`). Any address that is not loopback (`127.0.0.1`, `::1`, `localhost`) is refused when the config is loaded, since the listener takes no credential. Only `run --execute` starts it; a dry run does not, because it creates move requests. It serves two calls and answers `404` or `405` to anything else:

| Call | Body or query | Answer |
|---|---|---|
| `POST /ready` | `{"alias": "<alias>"}` and nothing else (`400` for any other field, such as a tier, `assign` or `source`; at most 1 kB) | `{"alias", "ready", "move", "phase", "reason", "progress"}` |
| `GET /ready` | `alias`, and `move` from the `POST` answer | the same |

A `POST` must be `application/json` (`415` otherwise), so a web page in a browser on the host cannot send one without a preflight the listener never answers, and a request whose `Host` header is not a loopback address is refused (`403`, against DNS rebinding). A refusal from the service (`403`, `404`, `409`, `422`) is passed on as `{"error": "<reason>"}` with its status; any other failure of the service, the token refused among them, is `502` with no detail of the service's.

**The service's routes** (agent token, like every `/api/agent/` route; no admin token):

| Call | Does |
|---|---|
| `POST /api/agent/ready` `{"artifact": "<alias>"}` | The alias's current artifact. First refused, even with its copy on the serving tier, when it is removed or being removed (its copies stay verified until the removal jobs run), assigned to another tier (retired included) or a dependency of other models (`409`). Ready, meaning a verified copy on the serving tier of the artifact and of every dependency it needs ([tiering.md](https://github.com/cmacnichol/ModelHarbor/blob/main/docs/tiering.md), "Following a request"): `ready: true`, nothing created. Assigned to the serving tier: the assignment makes the copy, so its progress is reported and nothing is created. Assigned to another tier: `409` (a retired artifact says so; only the user changes an assignment). Otherwise a **one-time move request to the serving tier with source `agent`**, through the same `request_move` as `POST /api/moves`, so the user's mode for agent requests approves it at once or leaves it pending, and its refusals apply (requests turned off `403`, unknown alias `404`, superseded, removed or a dependency `409`). The request records the agent; that agent's open request for the same artifact is reused instead of a new one. The caller names no tier, no source and no assignment (`422` for any other field) |
| `GET /api/agent/ready?artifact=<alias>&move=<id>` | The same answer, read again, with the same refusals checked again (a model removed while `ready` waits ends the wait); changes nothing. Only the agent that made the request reads it (`404` otherwise) |

Both answer `403` when the calling agent does not reach the serving tier (the tier chose it, or its last tier report has it reached), and `409` when there is no serving tier. `phase` and `reason` are those of `GET /api/moves/{id}` ([tiering.md](https://github.com/cmacnichol/ModelHarbor/blob/main/docs/tiering.md), "Following a request"), so a missing dependency is a step whose reason names it, and its failure or block ends the wait. `progress` counts bytes across the artifact and its dependencies (verified copies whole, running copies by bytes done) and stays below 1 while any is missing; `ready` is true only when all are verified there.

**`ready <alias> [--hold] [--port PORT] [--host 127.0.0.1] [--health-path /health] [--timeout S] [--poll 2] [--daemon HOST:PORT] -- <command...>`**

- **The daemon's address**: `--daemon`, else `ready_listen` from `agent.yml` (`--config`, `MODELHARBOR_AGENT_CONFIG` or the system location; the file holds no token).
- **The port.** llama-swap's configuration documents `${PORT}` as a macro it replaces in `cmd` before running it; `ready` relies on nothing else (no environment variable). It does not look for the port inside the engine command (every engine spells it differently), so the port is given to `ready` as well, with `--port ${PORT}`. Without `--port`, `ready` waits without answering health checks, and llama-swap's `healthCheckTimeout` is never extended.
- **Already ready**: the command runs at once; the port is never bound.
- **Waiting**: `ready` answers every request to `--health-path` (default `/health`, llama-swap's `checkEndpoint`) on `--host`:`--port` with `503` and `{"progress": <0..1>, "message": "<alias>: <phase>: <reason>"}`, and `404` on other paths; never `200`. `progress` is the move's own progress (the running copy's bytes), kept at its last value while the move reports none, so it changes only when the copy moves: llama-swap restarts `healthCheckTimeout` when it changes. `pending` keeps waiting, its message saying it waits for the user's approval; `queued`, `running`, `waiting_room` and `waiting_agent` keep waiting.
- **Verified**: it stops listening, closes the port, checks that the port can be bound again (up to 10 s, as a server binds it), then launches the command. By default on macOS and Linux it is `exec`: the command takes over `ready`'s process, so llama-swap's signals reach the engine directly. On Windows, where exec does not replace the process, it starts the command, ties it to a job object that kills it when `ready` ends however it ends, passes Ctrl+C, Ctrl+Break and termination signals on to it, and exits with its code.
- **`--hold`** (issue 84) is for a short command that starts an independently managed server. After verification and port release, `ready` runs it as a child. A failed launch exits immediately with the command's status (127 if it could not be started). On success `ready` stays alive until signalled or its parent disappears. It leaves the health port to the server. `--timeout` only limits the wait for the serving copy. The hold does not monitor server health or shut down an external daemon. Pair it with a stop command as shown below.
- **Stopped while waiting** (llama-swap gave up, or a signal): it closes the port and exits at once. The move request is **not** cancelled: the copy is still wanted by policy, and the next start of the model finds it there or under way.
- **Its parent gone while waiting** (issue 130): `ready` checks every 0.5 s whether the process that started it is still there, and when it has gone, closes the port and exits with code 7, the move request kept as above. Nothing cancels it: the listener has no call for that, and the next `ready` for the alias reuses the agent's open request. On macOS and Linux the parent has gone when `ready`'s parent pid changes (an orphan is given to init, launchd or a subreaper). On Windows, which does not reparent, `ready` opens a handle to its parent at start and tests it; a reused pid cannot fool the handle. There `ready` is not llama-swap's child but its great-grandchild (llama-swap → `modelharbor-agent.exe` → the virtual environment's `python.exe` → the interpreter), and both launchers wait on their child and would outlive llama-swap, so it walks up through them and watches each and llama-swap; any one gone counts. A call to the daemon cannot be interrupted (its HTTP timeout is 30 s), so when `ready` is inside one and has not ended 2 s after the parent went, it closes the port and leaves at once with the same code. A parent already gone when `ready` starts is not watched, so `start` or a double fork can still start it on purpose. There is no switch to turn this off: run by hand, `ready` ending with its shell is what one wants. `ready`'s standard error and output are usually pipes to llama-swap, so a killed llama-swap leaves them without a reader: the lines `ready` writes then are lost, and the streams are pointed at the null device so the exit code stays 7 (issue 179; before, Python's failed flush at exit made it 120). The same holds for every other exit code below.
- **The daemon unreachable while waiting** for more than 30 s: exits as below.

| Exit code | When |
|---|---|
| the command's | it ran the command. On Windows a status code passes through unchanged: an engine ended by Ctrl+Break or Ctrl+C exits with `0xC000013A` (`STATUS_CONTROL_C_EXIT`, read as 3221225786 unsigned or -1073741510 signed), and so does `ready`. Before issue 130 `ready` turned it into -1 (`sys.exit` cannot take a number that large), which is the -1 the Windows run recorded for Ctrl+Break (issue 93, W7) |
| 2 | bad arguments: no command after `--`, an unreadable `agent.yml`, a bad `--daemon` or `--health-path` |
| 3 | the request was refused (unknown alias, retired, removed, superseded, a dependency, requests from agents turned off, the serving tier not reached) or the move ended `blocked`, `failed` or `cancelled`; the reason is on standard error |
| 4 | `--timeout` passed first |
| 5 | the daemon is not reachable, or `ready_listen` is not set in `agent.yml` |
| 6 | `--port` could not be bound, or was not free again in time |
| 7 | the process that started `ready` (llama-swap) has gone, while waiting, starting or holding with `--hold`, or running a Windows engine. An active child command is stopped |
| 128 + signal | stopped by a signal while waiting or holding: SIGTERM 143, SIGINT (Ctrl+C) 130, SIGHUP 129 on POSIX. On Windows too while waiting: Ctrl+Break gives 149 (SIGBREAK is 21; checked), Ctrl+C 130 (from the code; not sent). On Windows, termination by another process (`TerminateProcess`, which is how a Windows process is killed) is no signal: the exit code is the one the killer chose |

**When llama-swap stops.**

- **While `ready` waits**: `ready` ends within about a second with code 7 and frees the port, so a restarted llama-swap can start the model again; the copy carries on.
- **After the engine has replaced `ready` (macOS, Linux)**: `ready` is gone, and the engine is llama-swap's own child; stopping it is llama-swap's job. In the macOS run (issue 94, llama-swap v282 with `llama-server`), stopping llama-swap with SIGTERM left the engine running and bound to its port, and a restarted llama-swap answered from the old engine. ModelHarbor cannot see this from `ready`. In the [v283 retest](https://github.com/cmacnichol/ModelHarbor/issues/94#issuecomment-7794678213), SIGTERM stopped the engine and freed its port. Unloading first also worked. Check the installed version and verify the port is free before restarting.
- **While the engine runs under `ready` (Windows)**: the engine is in a job object that ends it when `ready` ends, however `ready` ends, and `ready` also stops it and exits with code 7 when its parent has gone. Killing `modelharbor-agent.exe`, the process llama-swap starts, ended the engine too (checked by hand on Windows 11). Tested with a stand-in parent that is killed (`backend/tests/test_ready.py`): `ready`, the engine and the engine's launcher are gone within the test's deadline. Not run with llama-swap itself in this check.

Tested on Windows, macOS and Linux CI against a stand-in engine (a small HTTP server run as the command) with the test polling the health path as llama-swap would: `backend/tests/test_ready.py`. For a parent gone, a stand-in parent starts `ready` (as `python -m` and through the console script) and then exits or is killed; the Windows-only tests also check the engine goes and the exit codes. The [v283 run](https://github.com/cmacnichol/ModelHarbor/blob/main/docs/research/acceptance-112b46b.md) exercised a real wrapper and `llama-server` on macOS and Linux. On both systems, killing llama-swap while `ready` waited freed the port, preserved the move request and returned 7 within one second. The second ready tier and automatic `pressure` rule remain deployment steps.

### LM Studio on macOS (researched 2026-12-11)

From the [LM Studio docs](https://lmstudio.ai/docs/developer/core/headless) and its command help, plus two read-only calls to an LM Studio server on Windows. The macOS checks below used an isolated headless installation.

| Topic | Finding |
|---|---|
| Running without the app window | `llmster`, a daemon without a window, installed on macOS by LM Studio's install script and run with `lms daemon up`, `status`, `down`. The desktop app can also start its server at login. Whether the daemon runs at boot under a service account with nobody logged in: not documented for macOS (there is a guide for Linux) |
| The server | `lms server start --port <n> --bind <address>` (default `127.0.0.1`; `0.0.0.0` for the network), `lms server stop`, `lms server status`. Whether `start` returns at once: not documented |
| Loading | `lms load <model key> --ttl <seconds> --identifier <name> -y`, `lms unload`, `lms ps --json`; over HTTP, `POST /api/v1/models/load` and `/unload`. Whether `lms load` waits until the model is loaded and fails with an exit code: not documented |
| Loading by itself | On by default: a request that names a model not loaded loads it, and it is unloaded after 60 idle minutes. Auto-evict, also on by default, keeps one such model in memory at a time |
| What is loaded | `GET /api/v1/models`: every model with `key`, `publisher`, `format` (`gguf` or `mlx`), `quantization`, `size_bytes` and `loaded_instances` (checked against a running server). There is no call for one model; filter the list |
| A model it does not have | A chat request for an unknown model, with nothing loaded, got `400` and "No models loaded" (checked). So a model that is not in its models folder fails; it is not fetched |
| Models folder | `<models folder>/<publisher>/<repository>/<files>`; the folder is the `downloadsFolder` setting. This is the layout of a tier's library folder below `hf/` |
| Adding a file | `lms import <file>` moves by default; `--copy`, `--hard-link`, `--symbolic-link`, `--user-repo <publisher/repository>`, `--dry-run`. Whether a file placed in the models folder is seen without a restart: not documented |
| MLX | Served on macOS and listed as `format: mlx`. The folder an MLX model needs: not documented |
| Callers | "Require authentication" in the server settings, tokens sent as a bearer token |

[Mac check, 2026-12-16](https://github.com/cmacnichol/ModelHarbor/issues/94#issuecomment-7784629871). With the desktop server disabled and nobody logged in at the console, a system LaunchDaemon started `llmster` 0.1.5-1 as the service account. `lms server start` exited 0 with the API ready and no chat model loaded. `lms load -y` exited 0 with one loaded instance visible immediately, and chat returned HTTP 200. This tested startup after logout. Startup at boot remains unverified.

Set `downloadsFolder` directly to `<model folder>/hf`. A promoted GGUF appeared in `GET /api/v1/models` within 0.35 seconds of the worker pass. After unload and demotion, the listing cleared in 3.3 seconds. The next promotion appeared in 0.25 seconds under the same daemon. A symlink to that folder gave stale listings, missed a promotion for over 30 seconds and blocked startup when its target disappeared. Check for the model key before loading.

Integration with llama-swap:

1. **The serving tier is LM Studio's models folder.** Set LM Studio's models folder to `<model folder>/hf`. Every artifact with a verified copy on the serving tier is then a model LM Studio has, with no import step and no second copy. LM Studio must not download into it; downloads stay ModelHarbor's.
2. **llama-swap starts LM Studio's server.** The check on Windows showed llama-swap cannot hold a request in front of a server that is already up. So the server is not left up: each LM Studio model in llama-swap's config has a start command that makes the model ready, then loads the model and starts the server, and a stop command that stops the server.

   ```yaml
   models:
     writer-large:
       cmd: modelharbor-agent ready writer-large --hold --port ${PORT} --health-path /api/v1/models -- lms-serve model-key ${PORT}
       checkEndpoint: /api/v1/models
       cmdStop: lms-stop ${PID}
       useModelName: writer-large
   ```

   `lms-serve` and `lms-stop` here are site scripts for a dedicated server. Give llama-swap the agent config location or add `--daemon` before `--`. Have the start script wait a bounded time for the exact model key in `lms ls --json`, run `lms load "$1" --identifier writer-large -y`, then `lms server start --bind 127.0.0.1 --port "$2"`. Fail on any error and unload on failed startup. Loading first keeps the models endpoint from passing health checks too soon.

   With llama-swap v283 a custom `cmdStop` replaces its normal termination signal. The stop script must also signal `ready`. For example, run `lms server stop`, `lms unload writer-large` and `kill -TERM "$1"` in that order, ensuring the signal is sent even on cleanup errors. Keep LM Studio models in one exclusive group. If llama-swap dies abruptly, check for a server left running before starting another.

   On macOS with v283 and llmster 0.1.5-1, the listener returned 503 during promotion. After the launch script exited, llama-swap served two chat requests (HTTP 200). Unloading through llama-swap stopped the server, unloaded the model and ended the hold. The running list was empty.

3. **Monitoring** (step 10) reads `GET /api/v1/models` as planned, and llama-swap's `/running`.

What this costs: LM Studio's own loading by itself and its keeping of several models are not used; llama-swap decides what runs. If that is not wanted, the simpler arrangement is item 1 alone, with LM Studio left running: everything on the serving tier is served, and a request for a model that is not there fails with the `400` above until it is moved.

On macOS with no console login (issue 94, llmster 0.1.5-1), setting `downloadsFolder` to the serving tier’s `hf` directory exposed both GGUF and MLX under `<publisher>/<repository>`. Filter `lms ls --json` by `type: llm` to exclude bundled embeddings. The CLI reported `safetensors` for the MLX directory and the API reported `mlx`. The tested GGUF key included the publisher while the MLX key ended in `@bf16`. Use the discovered keys. Other variants remain unverified.

Loading and starting GGUF, then MLX, then GGUF again took 3.56, 8.05 and 0.51 seconds respectively. Server start alone took 0.12–0.13 seconds. Each chat returned nonempty content. These timings exclude unload and stop.

### oMLX on macOS (researched 2026-12-11)

From the [oMLX repository](https://github.com/jundot/omlx): its README, `docs/admin-api.md` and `docs/usage-analytics.md`. Nothing was run.

| Topic | Finding |
|---|---|
| Running as a service | `omlx serve --model-dir <folder>` stays in the foreground, which is what a LaunchDaemon wants. `--headless` turns off only the web pages. Also a menu bar app and a Homebrew service. Settings in `~/.omlx/settings.json`; command-line flags win over it |
| Models folder | One `--model-dir`. It accepts model folders directly below it or two levels down as `<organisation>/<model>`, which is the layout of a tier's library folder below `hf/`. Its site says it also reads the Hugging Face cache and LM Studio's folders. Whether links are followed: not documented |
| Seeing a new model | `POST /admin/api/reload` rescans the folder. See the macOS checks below. |
| Several models at once | Yes: a pool of loaded models (chat, vision, embedding, reranker) with least-recently-used eviction under a memory limit (`--memory-guard`, `--memory-guard-gb`). Idle timeout and pinning per model in its admin page |
| Loading by itself | Not stated outright; the pool loads and evicts. To check |
| Load and unload by call | `POST /admin/api/models/<id>/load` and `/unload`, and `POST /v1/models/<id>/load` and `/unload`; no body |
| What is loaded | `GET /admin/api/models` (load state, size, settings) and `GET /admin/api/activity` (loaded models and what is running now; meant for polling) |
| Usage | `GET /admin/api/stats?scope=session|alltime&model=` and `GET /admin/api/usage?range=today|7d|…&model=`; it keeps its own usage database |
| A model it does not have | Status and message not documented. To check |
| Its own downloads | It can download from Hugging Face (`POST /admin/api/hf/download`). No documented way to turn that off |
| Callers and admin | `--api-key`; listening on the network requires a main key. The admin calls take the main key as a bearer token |
| Disk cache | A paged cache on the SSD (`--paged-ssd-cache-dir`, default size half the free disk). It is not a tier and is budgeted apart from weights |

Integration based on the macOS run below (2026-12-16 decision, issue 203).

1. **Model folder.** Point oMLX at `<model folder>/hf` under the serving tier, for example `/opt/ai/models/hf`. A verified copy can still be waiting for discovery. The service account must be able to read every model folder. In the macOS check on 2026-12-13, oMLX 0.8.6rc2 discovered MLX models two levels down and exited at startup if a folder was unreadable.
2. **Pending refresh.** A verified addition, replacement or removal on the serving tier marks each monitored oMLX engine as pending on the Engines page. The agent automatically calls `POST /admin/api/reload` only when fresh activity and model responses confirm that nothing is loaded or busy. Unknown or conflicting state defers the refresh. **Refresh now** warns that every loaded model will unload. Confirming allows one immediate attempt on the next agent poll, for this engine and change only. A transfer never authorizes an unload. Refresh approval does not bypass [transfer guards](https://github.com/cmacnichol/ModelHarbor/blob/main/docs/tiering.md#guards).
3. **Discovery after reload** (issue 215). Engines shows **Discovery unconfirmed** until a subsequent `GET /admin/api/models` report lists each new verified MLX copy by its serving tier and relative folder. Only an observed `model_path` counts. The folder cannot identify a revision. Each placement has a new identifier, so replacing a copy in place requires a fresh observation. Removed copies drop out. The service checks reports 1, 2, 4, 8 and every eighth report thereafter, starting over on progress or another reload. Ordinary load checks continue every poll. A missing folder or unreadable response leaves the warning in place without another reload or transfer. If it persists, check the agent version, tier mapping, oMLX model directory, read permissions and admin key.
4. **oMLX is left running on its own**; llama-swap does not start it. Unlike LM Studio, its value is the pool of several loaded models and its cache, and one process per model under llama-swap would give both up.
5. **Monitoring and usage** (steps 10 and 11) read `/admin/api/activity` and `/admin/api/stats`; the agent sends the differences between polls.

The service stores the latest serving change on the tier and the last acknowledged refresh per engine. This coalesces changes and keeps newer work pending when an earlier refresh finishes. Upgrade both the service and the agent. After an engine report the executing host agent claims pending work through `POST /api/agent/engines/refresh` and acknowledges it through `POST /api/agent/engines/refreshed`. The local agent uses the same rules in process. Dry runs never reload. The engine URL and admin key come from the agent's configuration and environment.

The explicit approval expires after one minute and is consumed on claim, even if the call fails. A claim also expires after one minute. A failed or lost refresh remains pending for an idle check or another confirmation. The idle check and reload are separate calls, so a new request can still arrive between them.

A request for a missing model fails at oMLX until the copy is verified and oMLX has discovered it. A future proxy could hold the request through promotion and any pending refresh, subject to the same refresh policy.

Checked on the Mac (issue 94, second run, 2026-12-14, oMLX 0.8.6rc2 on a scratch folder):

- A request for a model it has but has not loaded loads it and is answered.
- A model it does not have: `404`, `{"error": {"type": "not_found_error", "message": "Model '...' not found. Available models: ..."}}`.
- A copy written to the folder is not seen until `POST /admin/api/reload` (a request for it gets the 404).
- `reload` unloads every loaded model (`loaded: false`); the next request loads it again. This is why step 2 defers the refresh.
- The name it gives a model is the repository's last part (`<repo>` of `hf/<owner>/<repo>`).
- `GET /v1/models/status` and `/admin/api/models` give `model_path` as the model's folder, not a file; `/admin/api/activity` lists loaded models under `active_models.models[]`. The updated adapter reads both shapes (issue 181). Active or waiting requests and a load in progress count as busy. The [macOS acceptance run](https://github.com/cmacnichol/ModelHarbor/blob/main/docs/research/acceptance-112b46b.md) confirmed the removal guard.
- The admin routes need the main key on loopback too.

Checked again on macOS (issue 215, 2026-12-17, oMLX 0.8.6rc2). A scratch instance started with an empty model directory. An embedding request returned 404 both before and after the local agent placed a verified MLX copy through a download job backed by a local file source. The next worker pass automatically reloaded the idle engine. Engines showed the folder as unconfirmed until the following inventory report. The same request then returned 200 and a 1,024-value embedding without a restart or manual refresh. The host agent path was tested with a stand-in engine.

**GGUF identification (checked on macOS, 2026-12-17).** oMLX can report a generated `gguf/<model>` directory outside the tier. The host agent inspects its immediate `.gguf` entries. All must be symlinks to existing GGUF files in one managed library folder. Exactly one target must be a weight. Targets starting with `mmproj` are projectors. The agent reports the weight's tier, folder and relative filename so the service can distinguish variants. It reads no weights and never guesses from a model ID. If identification fails, the existing explicit `models:` mapping still applies. An unidentified load keeps the [serving guard](https://github.com/cmacnichol/ModelHarbor/blob/main/docs/tiering.md#guards) in force.

Still to check: whether it serves models from the Hugging Face cache or LM Studio's folders that ModelHarbor does not know about; whether its own downloader can be kept from writing into the serving tier.

### Fallback: the agent in the path

Not needed for engines started by a command. It is the small proxy of our own that LM Studio on Windows and oMLX wait for, and is not scheduled. The design:

- **One listening address per engine**, set on the engine in the agent's config (`listen: 0.0.0.0:9002`), off unless set. The LLM gateway's route for that engine points at it. The engine itself can then listen on localhost only, and the firewall rule that today admits callers to the engine's port moves to the agent's.
- **Callers** are checked by a token the gateway sends, or by an address list; the caller's own headers for the engine are passed on untouched.
- **What it reads**: the `model` field of a JSON request body (`/v1/chat/completions`, `/v1/completions`, `/v1/embeddings`, `/v1/responses`). Every other request passes through unread. `GET /v1/models` answers with the engine's list plus the artifacts that can be made ready.
- **Ready**: the request is passed on and the answer streamed back as it comes, with nothing buffered. This is the path almost every request takes, so it must add no delay worth measuring.
- **Engine start needed** (`at-start` engine, model on the serving tier): the request is held while the engine starts, up to `hold_s` (default 120), then passed on.
- **Copy needed** (not on the serving tier): the agent asks for the move and answers at once with `503`, a `Retry-After` header and an OpenAI-style error saying the model is being made ready. Minutes are too long to hold a connection.
- **Fallback**: a gateway that retries or falls back on `503` (LiteLLM [honours `Retry-After`](https://docs.litellm.ai/docs/proxy/reliability) and can fall back to another model group) can answer the client from another model while the copy runs.
- **What it gives besides**: an exact request count and the token counts from each answer for step 11, also for engines with no counters, and an exact "a request is running" signal for the in-use guard and for refusing an engine start.
- **What it costs**: the agent is on the path of every request to that engine. If the agent stops, so does that route, until the service manager restarts it; a gateway can keep a direct route to the engine as its fallback. It runs apart from the file-job loop (its own command, `modelharbor-agent front`), so a 50 GB copy does not slow requests.
- **The plan's rule** that ModelHarbor does not route client traffic is narrowed, not dropped: clients still have one front door, the LLM gateway; the agent sits between the gateway and the engine on the inference host.

Still to decide when this is built:

- **LM Studio on the Mac**: llama-swap starting its server, or LM Studio left running with the serving tier as its models folder. After the checks on the Mac.
- **Memory.** Whether the model fits beside what is loaded is the engine's to refuse today; the memory budget in Settings could refuse it earlier.

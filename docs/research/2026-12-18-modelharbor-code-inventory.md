# What ModelHarbor has today for serving (2026-12-18)

> Research report from the design session of 2026-12-18, written by a research agent from documentation and source reading. Nothing in it was run against a live system unless it says so. File paths without a link are in the ModelHarbor repository.

ModelHarbor today watches engines and moves files. It does not run engines. Outside llama-swap, the only things it does to an engine are an oMLX rescan (`POST /admin/api/reload`) and a launcher that llama-swap calls as a model's `cmd` (`modelharbor-agent ready`). It has no process supervision, no inference proxy, no load/unload/swap logic, no TTL and no groups. The docs pick llama-swap as the start/stop layer; nothing in them plans to replace it.


## 1. Engines: config, adapters, reads and writes

**Config — implemented.**
- `agent.yml` `engines:` list: `name`, `type`, `url`, `loads`, `profile`, `models` (id → tier:folder), `key_env`, `config`, `ui_url`. Parsed in `backend/src/modelharbor/agent/config.py:120-138`; example in `deploy/agent/agent.example.yml:62-86`.
- `ready_listen` (loopback only) is parsed at `agent/config.py:58,71-89`.
- `harbor.yml` `engines:` (for the service's own local agent) is `EngineConfig` in `backend/src/modelharbor/config.py:127-138,153`.
- There is no per-engine "may start: off/propose/automatic" setting anywhere in code. It is only in docs (see 9).

**Adapters — implemented, read-only except oMLX.** File: `agent/engines/adapters.py`.
- lm-studio `:215-245` reads `/api/v1/models`, falling back to `/api/v0/models`.
- llama-server `:266-328`: router mode via `/models`; single model via `/props`, `/slots`, `/metrics`.
- omlx `:391-455` reads `/admin/api/models`, `/activity` and `/stats`.
- splash `:477-501` reads `/v1/models` or `/health` plus the profile file.
- llama-swap `:559-610` reads `GET /running` and `GET /api/metrics/activity` only; the docstring at `:575-578` says no other endpoint is called.
- `agent/engines/swap.py:120-148` reads llama-swap's config file for each model's `cmd` and pulls the `ready <alias>` out of it.
- Reports carry loaded, busy, requests and token deltas (`agent/engines/__init__.py:7-26`; deltas in `adapters.py:59-85`). The engine poll runs every 15 s (`runner.py:336,673-680`).

**Writes to an engine:**
- The only one is `refresh_omlx` (`agent/engines/__init__.py:192-211`). It sends `POST /admin/api/reload`, after an idle check or a one-time UI approval.
- It is claimed by the host agent at `runner.py:660-671` and run by the local agent at `local.py:555-562`.
- Nothing calls load, unload, start, stop or restart on an engine, and nothing writes an engine config file. Writes found in the agent and tiers code are only the tier marker (`executor.py:98`) and transfer files.

## 2. Engine profiles and workloads

**Workload — record only.**
- Table `workload` (`catalog/models.py:417-429`): name, artifact_id, engine, profile JSON, local_only.
- No API route, no UI page and no MCP tool creates or edits one. The route list in `api/*.py` has none, and the frontend only shows "workload" as an in-use reason (`ArtifactControls.tsx:15`, `api.ts:194`).
- `docs/host-agent.md:33` says workloads are "written by hand". The table is read only by the in-use guard (`tiers/state.py:108`) and by removal refusals (`tiers/removal.py:126`).

**EngineProfile — partial, record only.**
- Table `engine_profile` (`catalog/models.py:432-449`).
- Created and updated automatically from agent reports (`tiers/engines.py:377-395`); hand-written rows are left alone.
- Shown read-only on the Engines page (`api/engines.py:134-140,181-183`; `frontend/src/pages/Engines.tsx`).

**Effect on the host — none.** `docs/plan.md:39` says "Initially records only ... Applying a change (write the profile, restart the engine) ships later with approval rules". `docs/plan.md:79`: "Later | Applying workload and engine-profile changes; playground | Not started".

## 3. Process management

**Partially implemented, only inside `ready`.**
- `agent/ready.py:631-698`: on POSIX it `os.execvpe`s the engine command in its own place. On Windows (and with `--hold`) it `subprocess.Popen`s the command, ties it to a kill-on-close job object (`:572-617`), forwards signals and kills the child when its parent (llama-swap) goes (`:268-353`).
- So llama-swap remains the parent and supervisor; `ready` is a wrapper it launches.

**Absent:**
- The daemon (`runner.py`) spawns no engine processes.
- No launchctl or systemd control. Only `mount` is shelled out to (`agent/mounts.py:108`).
- No code writes a llama-swap config or a launchd plist for an engine. `swap.py` only reads the config, and `api/agents.py:268` only links the agent's own plist template (`deploy/agent/macos/com.example.modelharbor-agent.plist`).
- "llama-swap config, written by the agent from the catalog" is docs only (`docs/host-agent.md:691,708`).

## 4. HTTP proxying, streaming and Playground

**Absent.**
- No `/v1/chat/completions` passthrough, no `StreamingResponse` or SSE, and no `/v1/models` served by ModelHarbor; searching `backend/src` and `frontend/src` finds none.
- The only chat call is the assistant's non-streaming client: `llm/client.py:68-90` posts `/chat/completions` to the gateway.
- Playground is absent: there is no page in `frontend/src/pages`. `docs/plan.md:62`: "Low priority ... ModelHarbor does not route client traffic".
- The agent-as-reverse-proxy design (`modelharbor-agent front`, 503 + Retry-After, streaming passthrough) is docs only, at `docs/host-agent.md:886-904`, and "is not scheduled" (`:888`).

## 5. LLM gateway, Manifest and LiteLLM

**Implemented as a client only.**
- `llm/__init__.py:1` reads "Assistant: LLM calls through the Manifest gateway"; `llm/client.py:1` describes itself as a client for the Manifest gateway.
- Calls made: `GET /models` (the Test button, `client.py:36-66`) and `POST /chat/completions` (`:68-90`). Config is in `config.py:89-93` and is overridable in Settings (`api/settings.py:117-136`).
- Nothing reads or writes gateway routes or model lists, beyond the Test button's `/models` read.
- `POST /api/usage` accepts `source: "gateway"` (`api/automation.py:166-184`), but nothing on the gateway side calls it.

**Naming.** "Model manifest" is a different thing: `manifests/<alias>.yml` on the flash share (`CONTEXT.md:85-87`; `AGENTS.md:3` says the two must not be confused).

**LiteLLM** appears only in docs. Its pre-call hook was researched and not adopted (`docs/host-agent.md:676-686`, `docs/plan.md:160`). `docs/host-agent.md:686` notes the homelab gateway "is not LiteLLM, and no hook was found in its documentation".

## 6. Agent↔service protocol

**Implemented. Plain HTTP polling, outbound only; no long-poll or websocket.**
- `/jobs/claim` returns 204 at once when there is nothing to do (`api/agent.py:379-389`).
- Intervals: job poll 10 s, ping 30 s, engine poll 15 s, lease 600 s (`config.py:112-115`; `runner.py:336,591-594`).
- The main loop runs one job at a time (`runner.py:4,858-886`). Ping, engine poll and access checks run on their own threads (`runner.py:888-893`).
- Job kinds: `copy`, `remove`, `download`, `scan`, `import` (`agent/spec.py:48`). There is also a side-channel claim on the engine thread for oMLX refresh: `POST /api/agent/engines/refresh` and `/refreshed` (`api/agent.py:523-532`; `tiers/refresh.py`).

**Could a "load this model now" command ride on it?**
- Not as a job: it would queue behind a long copy.
- It could ride the oMLX-refresh pattern on the engine thread. Latency would be bounded by `engine_interval_s` (15 s), which is too slow for request-time swapping.
- The only low-latency path today runs the other way: llama-swap → `ready` → loopback listener → `POST /api/agent/ready`, synchronous (`agent/listener.py`; `api/agent.py:638-686`).

## 7. Demand trigger / automation rule

**Partial. The rule is built, but "workload request" detection is not.**
- `CONTEXT.md:151` defines the trigger as including "a workload request for an artifact that is not on `mac-ssd`". In code, `demand_aliases` (`tiers/jobs.py:212-225`) counts requests per artifact within `demand_days` and keeps those with at least `demand_uses` (defaults 7 days and 1 use; `tiers/automation.py:47-53`).
- Those counts come from `usage_hour` (engine reports) plus `usage_event` (`POST /api/usage`) (`tiers/engines.py:430-441`). The policy side is `rule_demand` in `tiers/policy.py:486-520`.
- The rule is evaluated each worker pass (`jobs.interval_s`, 30 s; `tiers/jobs.py:228-248`).
- No code sees a client request for a model that is not on the serving tier.
- The one real-time path is `ready`: llama-swap starts the model's `cmd`, `ready` asks for a one-time move to the serving tier (source `agent`), waits for a verified copy, then starts the engine (`api/agent.py:638-666`).

## 8. In-use guard

**Implemented.**
- Agent reports go to `POST /api/agent/engines` (`api/agent.py:498-509`), then `engines.record` writes `EngineState`, `UsageHour` and `EngineProfile` (`tiers/engines.py:258-312`).
- Read by:
  - `in_use_reasons` and `in_use_ids` (`tiers/state.py:90-119`);
  - `unknown_load` for the serving tier (`tiers/state.py:45`);
  - `ArtifactView.in_use` (`tiers/policy.py:108-110`) and the planner's `_in_use_closure` and guards (`policy.py:233-246,313-316,940-943`);
  - removal previews (`tiers/removal.py:115-130`).
- Fresh read before a destructive step: `runner._in_use` (`runner.py:682-696`) re-reads the engines and calls `fresh_guard` (`tiers/engines.py:193-218`) through the job-progress route (`api/agent.py:466-471`).
- Fail safe: an engine that stops answering keeps its last report (`tiers/engines.py:258-261`).

## 9. What the docs say

**Decided:**
- "llama-swap is adopted for engines started by a command" (`docs/host-agent.md:644`; `docs/plan.md:61,158`).
- It is reached through its start command `modelharbor-agent ready <alias> -- <command>` (`plan.md:61`; built per `host-agent.md:733-786`).
- Starting an engine is meant to be "a setting per engine ... off, propose or automatic" (`host-agent.md:642`; `plan.md:60`). It is not in code.
- oMLX "is left running on its own; llama-swap does not start it" (`host-agent.md:861`).
- One inference host and one serving tier (`plan.md:34`).
- "ModelHarbor does not route client traffic"; clients have one front door, the LLM gateway (`plan.md:62`; narrowed but not dropped at `host-agent.md:899`).

**Planned in docs only:**
- Writing llama-swap's config from the catalog: one entry per servable artifact (`host-agent.md:691-708`). Constraint at `:730`: write it only when the servable set changes, because a reload unloads running models (observed at `:721`).
- "Engine job": write the profile and restart the engine through the service manager (`host-agent.md:634`).
- `modelharbor-agent load <alias or workload>` and an agent-served `GET /v1/models` (`host-agent.md:629`).
- The agent-in-path proxy (`host-agent.md:886-904`).
- The long-term goal of answering model requests: "Not scheduled" (`host-agent.md:625`; `plan.md:61`).

**Explicitly out of scope or deferred:**
- "LM Studio on Windows is out of scope until our own small proxy is built" (`host-agent.md:645`; `plan.md:61,158`).
- Playground "Low priority" (`plan.md:62,79`).
- A second inference host is parked (`plan.md:34`).

**Open:**
- Whether the agent passes the inference request on, and who can reach its listener (`plan.md:161`).
- LM Studio on the Mac: llama-swap-started or left running (`host-agent.md:903`).
- A memory-budget refusal (`host-agent.md:904`).

**What the docs say llama-swap itself provides:** "ttl idle unload, groups ..., /running, unload calls, logs" (`host-agent.md:673`). They also note it "starts and stops the engine processes itself" (`:674`). No doc proposes ModelHarbor taking these over.

## 10. Size signals

**Lines of code:**

| Area | Lines |
|---|---|
| `backend/src/modelharbor/agent/` total | 6,508 |
| Engine adapters (`engines/__init__.py` 232, `adapters.py` 610, `swap.py` 148) | 990 |
| `ready.py` 801 + `listener.py` 223 | 1,024 |
| `runner.py` (whole daemon; engine thread `:657-680`) | 923 |
| Service side: `tiers/engines.py` 441, `tiers/refresh.py` 120, `api/engines.py` 207, `/ready` routes `api/agent.py:540-686` (~150) | ~920 |
| Policy and jobs: `tiers/policy.py` 1,103, `tiers/jobs.py` 692, `tiers/dispatch.py` 1,219 | 3,014 |
| Gateway client: `llm/` (`client.py` 109, `provider.py` 104, `tasks.py` 139) | 352 |
| Frontend `Engines.tsx` | 220 |

**Tests** (count of `def test_`, parametrized cases not expanded):

| File | Lines | Tests |
|---|---|---|
| `test_engines.py` | 494 | 27 |
| `test_engines_page.py` | 357 | 16 |
| `test_llama_swap_ready.py` | 639 | 25 |
| `test_ready.py` | 1,177 | 42 |
| `test_ready_streams.py` | 235 | 5 |
| `test_ready_tiers.py` | 347 | 22 |
| `test_host_agent.py` | 2,208 | 91 |
| `test_automation.py` | 991 | 51 |
| `test_policy.py` | 714 | 60 |
| `test_llm.py` + `test_llm_provider.py` | 387 | 28 |

oMLX refresh is tested in `test_engines.py` and `test_host_agent.py`.

## llama-swap features against ModelHarbor today

| llama-swap feature | ModelHarbor |
|---|---|
| Start/stop engine processes on demand | Absent. The `ready` wrapper only runs under llama-swap. |
| Swap on model name in the request | Absent: no proxy. |
| Load/unload calls | Absent, except the oMLX reload. |
| Idle TTL unload | Absent. The idle rule demotes files from the serving tier, not memory. |
| Health checks | Partial. Engine reachability is read every 15 s; `ready` answers llama-swap's health check with 503 while waiting. Nothing gates traffic. |
| OpenAI proxying and streaming | Absent. |
| Groups / exclusive sets | Absent, in code and docs. |
| Preload hooks | Absent. |
| Log streaming | Absent; `activity: log` is reserved but "no adapter reads yet" (`docs/host-agent.md:327`). |
| `/v1/models` | Absent; docs only (`host-agent.md:629,892`). |
| `/running` | Partial. Loaded state is collected and shown at `/api/engines`, but only from engines. |
| `/unload` | Absent. |

The pieces that would carry over are the adapters, the in-use guard, the `ready` move-request flow, the oMLX claim/approve pattern, and Windows child-process supervision (job objects, parent watch).

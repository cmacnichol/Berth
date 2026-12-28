# oMLX check

A check by hand that Berth works with a real oMLX ([issue 28](https://github.com/cmacnichol/Berth/issues/28)). What was seen is in [design.md](design.md), "What oMLX does".

| Run | With | Not run |
|---|---|---|
| 2026-12-22, sections 1 to 3 | oMLX 0.8.8, two chat models of 19 and 26 GB, one of 60 GB with a DFlash draft, and an embedding model | "Tokenizer", "Failed load", "A draft that cannot be loaded" |
| 2026-12-25, all sections | oMLX 0.8.9, a small chat model, one of 3.6 GB with a Gemma assistant as its draft, and an embedding model. For section 5 a test ModelHarbor at 1d7d11b | "Tokenizer" (no such model on the Mac), "Client leaves while the prompt is read" |
| 2026-12-26, section 4 with "Request settings" | oMLX 0.8.9 on macOS 27.2.1, two small chat models of 1 and 3.6 GB. What is done on oMLX's page here went through the admin API that the page uses | – |

Every step that was run passed. Two small defects turned up beside them (issues [118](https://github.com/cmacnichol/Berth/issues/118) and [119](https://github.com/cmacnichol/Berth/issues/119)), and one between Berth and ModelHarbor ([issue 120](https://github.com/cmacnichol/Berth/issues/120)). All three have been corrected since, the last one in ModelHarbor, and not run again.

**Changed on 2026-12-26** (issue 133): section 4 used `temperature` where it now has `max-context-window`, because `temperature` is a request setting now, and "Request settings" at its end is new. The owner approved the run of that day only. **Changed on 2026-12-27**: the row "Unknown" of section 4, because Berth now refuses a setting that it does not offer.

**The owner approved it on 2026-12-22**, to be run directly on the Mac when the macOS testing is done ([issue 28](https://github.com/cmacnichol/Berth/issues/28)). The approval covers the check as this page describes it: a second, separate oMLX, not the installed one. The step "Client leaves while the prompt is read" was added afterwards, and the owner approved it too, on the same day. Any change to the inference host itself, such as its services, firewall, installed engines or LLM gateway, still needs an approval of its own. Section 3, "Drafting", was approved on the same day, with the same two chat models, and then with a third one of 60 GB and its DFlash draft. "A draft that cannot be loaded" needs a new folder among the models and has not been run. Other models need the owner's yes.

**The owner approved the rest on 2026-12-25**, for the run of that day: "The state hook", sections 4 and 5, and the steps that need a broken folder. Such a folder goes into a model folder made for the test, never into the catalog's serving tier. The test ModelHarbor of section 5 has data of its own and copies of small models, and is removed afterwards. Models that are already on the host may be used. Before anything is downloaded or unloaded, the owner is asked again.

The check starts a second oMLX of its own, on another port and with its own data folder, and does not touch the installed service. That matters: Berth unloads every model it did not load itself, so it must never be pointed at an oMLX that others still use.

Agree on these before starting:

- A time when about twice the size of the largest test model is free in memory beside what the host runs.
- Two MLX chat models that are already on the host and that nobody updates meanwhile. One of them should be a build that needs the compatibility tokenizer. An MLX embedding model may be a third.
- That the version of the test oMLX is the one that will be used, `omlx --version`. The behaviour was read in 0.8.5, 0.8.6rc2 and 0.8.8.

## 1. Set up

The commands are for zsh on macOS, in the repository's folder. `local/` is ignored by Git. `<models>` is a folder with one folder for each test model, `<first>` and `<second>` are the names of two of them, and `<pool>` is a number of GB that holds the larger model with its overhead but not both.

```zsh
export T="$PWD/local/omlx-check" M="<models>"; mkdir -p "$T/data" "$T/omlx"; umask 077
```

```zsh
openssl rand -hex 24 > "$T/omlx.key"; echo check-inference-key > "$T/inference.keys"; echo check-admin-key > "$T/admin.key"
```

```zsh
cat > "$T/berth.yml" <<YML
listen: 127.0.0.1:18080
keys: { inference_file: $T/inference.keys, admin_file: $T/admin.key }
memory: { budget_gb: <pool> }
data_dir: $T/data
drain_after_s: 10
models: { folders: [$M], default_engine: { mlx: omlx } }
engines:
  omlx:
    type: omlx
    endpoint: http://127.0.0.1:18001
    admin_key_file: $T/omlx.key
    formats: [mlx]
    memory_pool_gb: <pool>
    overhead_factor: 1.15
    overhead_gb: 1.2
    settings: [task, parallel, idle_unload_s, resident, memory_gb]
YML
cat > "$T/data/workloads.json" <<JSON
{ "version": 1,
  "models": {
    "first": { "format": "mlx", "files": { "model": "$M/<first>" } },
    "second": { "format": "mlx", "files": { "model": "$M/<second>" } } },
  "workloads": { "check": { "alias": "first", "profile": { "parallel": 2 } } } }
JSON
uv run berth check --config "$T/berth.yml"
```

Expected: `3 names can be served`.

Start the test oMLX in a second terminal, with `T` and `M` set there too. The key goes in through the environment, not the command line. `<guard>` is a number of GB clearly above the pool.

```zsh
OMLX_API_KEY="$(cat "$T/omlx.key")" omlx serve --host 127.0.0.1 --port 18001 --base-path "$T/omlx" --model-dir "$M" --memory-guard-gb <guard>
```

Then Berth in a third, and leave both running:

```zsh
uv run berth serve --config "$T/berth.yml"
```

In the first terminal:

```zsh
B=http://127.0.0.1:18080 O=http://127.0.0.1:18001 U="Authorization: Bearer check-inference-key" A="Authorization: Bearer check-admin-key" K="Authorization: Bearer $(cat "$T/omlx.key")"
ask() { curl -sN -w '\nfirst byte %{time_starttransfer} s, total %{time_total} s\n' $B/v1/chat/completions -H "$U" -d "{\"model\":\"$1\",\"stream\":${2:-true},\"max_tokens\":${3:-200},\"messages\":[{\"role\":\"user\",\"content\":\"Count from one to fifty in words.\"}]}"; }
state() { curl -s $B/api/v1/state -H "$A" | python3 -m json.tool; }
inside() { curl -s $O/admin/api/activity -H "$K" | python3 -c 'import json,sys; [print({k: m[k] for k in ("id", "is_loading", "active_requests", "waiting_requests", "idle_seconds", "pinned", "ttl_remaining_seconds", "actual_size")}) for m in json.load(sys.stdin)["active_models"]["models"]]'; }
leave() { python3 -c 'import json, sys, time; print(json.dumps({"model": sys.argv[1], "stream": True, "max_tokens": 50, "messages": [{"role": "user", "content": f"{time.time()} " + " ".join(f"Item {i} costs {i * 7919 % 1000}." for i in range(int(sys.argv[2]))) + " Which item costs most?"}]}))' "$1" "$2" | curl -sN -m "$3" $B/v1/chat/completions -H "$U" -H 'Content-Type: application/json' -d @-; }
follow() { for i in $(seq 30); do date +%T; inside; state | grep -E '"(alias|phase|in_flight)"'; sleep 0.5; done; }
```

## 2. Check

Write down each result with the oMLX and macOS versions; they are wanted for the release pilot (issue 13) too.

| Step | Do | Expected |
|---|---|---|
| Names and folders | `curl -s $O/v1/models/status -H "$K"` | `id` is the folder's name and `model_path` the path registered in Berth. With a model folder that is a link, note which of the two paths is shown |
| Set up well | `state` | Under `engines`: `answers` true, `waits_for` null, no `problems`. Any problem listed is a finding |
| Cold load | `ask check` | A pause, then `data:` lines with text, ending in `[DONE]`. Note the time to the first byte, and that an empty chunk and one with only the role come before the text |
| Warm reuse | `ask check` | No pause. `inside` shows one model |
| Its size | `inside`, against `size_bytes` in `state` | `actual_size` is not above it. If it is, `overhead_factor` or `overhead_gb` is too low: note both sizes and the size of the files |
| Queue | `ask check true 800 & ask check true 800 & ask check true 800 & sleep 3; state; inside; wait` | 2 in flight and 1 queued in Berth, never more than 2 active in oMLX |
| Eviction | `ask second` | `first` is unloaded, then `second` loads. `inside` never shows both |
| Guarded unload | `ask second true 800 &`, then at once `ask first; wait` | The answer from `second` is complete. Only then is it unloaded, and `first` loads |
| Client leaves, streamed | `ask first true 2000`, stopped with Ctrl-C after a few lines, then `inside` | No active request within 2 seconds |
| Client leaves, not streamed | The same with `ask first false 2000` | Note how long the request stays active. Berth keeps its place until then: `in_flight` in `state` |
| Client leaves while the prompt is read | `ask first`, so that it is loaded. `leave first 4000 60` sends a long prompt, a new one each time because oMLX keeps what it has read. Raise 4000 until the first text takes over 5 s. Then `leave first 4000 2; ask second \| tail -3 & follow; wait`: the client leaves after 2 s, before any text, and a request for `second` wants its room | While `inside` shows the request in `first` as active, `state` has it `in_flight` too and `first` stays loaded. Only then is `first` unloaded, and `second` loads and answers. Note how long the request stayed active after the client had left. If text came within the 2 s, raise 4000 and repeat |
| Unload from outside | `curl -s -X POST $O/admin/api/models/<first>/unload -H "$K"`, then `state`, then `ask first` | The load is gone from `state` within about 2 seconds, and the request loads it again |
| Load from outside | With `first` loaded: `curl -s -X POST $O/admin/api/models/<second>/load -H "$K"` | Berth logs that it did not load it, and unloads it within a few seconds. `first` still answers. If both do not fit, oMLX may itself refuse or evict; note which. What the catalog is told meanwhile is a step of its own: "The state hook" below |
| Away | `ask first`, then stop the test oMLX with Ctrl-C. Wait for Berth's log line, then `state; curl -s $B/v1/models -H "$U"`. Run `ask first &`, start oMLX again within a minute, `wait; state` | Berth logs that the engine does not answer. `first` has the `phase` `unknown` in `state`, and `load` is `unknown` in the model list. The request waits, and is answered after the restart. Then the phase is `loaded` again. Note how long oMLX takes to start |
| Failed load | Only when `$M` is a folder made for the test: make `$M/broken`, a copy of a small model with its weight file cut off after some MB (`cp -c` for the copy, then `truncate -s 50m`), restart the test oMLX, register the folder as `broken` in Berth's UI, and `ask broken` twice | `502` with a reason and no path in it, both times. With empty weights, or a `config.json` of `{}`, oMLX does not list the folder, and the reason is that it does not find the model. That is another case |
| Tokenizer | Cold load and a streamed answer with the build that needs the compatibility tokenizer | Readable text. A failed load gives `502`, and the reason is in oMLX's log |
| Embeddings | Only with an embedding model: register it with `task: embeddings` and call `/v1/embeddings` | A vector, and `model_type` `embedding` in the status |
| Stop | Ctrl-C in Berth's terminal while `ask first` runs | The answer is complete, Berth prints `stopped`, `inside` shows no model, and oMLX still runs |

### The state hook

It reads what Berth tells the catalog about oMLX ([hook-contract.md](hook-contract.md), "State"). Berth answers the hook only with the catalog source, so it gets a second host config here. It needs no catalog: nothing listens at the catalog's address, and Berth uses the inventory it finds on disk, which is written by hand. Stop Berth first, and leave the test oMLX running.

```zsh
mkdir -p "$T/hook-data"; openssl rand -hex 24 > "$T/hook.token"
sed -e "s|^data_dir:.*|data_dir: $T/hook-data|" -e "s|^models:.*|models: { source: catalog, default_engine: { mlx: omlx } }|" "$T/berth.yml" > "$T/hook.yml"
cat >> "$T/hook.yml" <<YML
hooks_listen: 127.0.0.1:18767
catalog: { url: "http://127.0.0.1:18770", token_file: $T/hook.token, inventory_cache: $T/hook-data/inventory.json }
YML
cat > "$T/hook-data/inventory.json" <<JSON
{ "generated_at": "by hand", "models": [
  { "alias": "first", "revision": "first@check", "format": "mlx", "engines": ["omlx"],
    "bytes": $(($(du -skL "$M/<first>" | cut -f1) * 1024)), "on_serving_tier": true,
    "files": { "model": "$M/<first>" }, "dependencies": [], "drafts": [] } ] }
JSON
echo '{ "version": 1, "models": {}, "workloads": { "check": { "alias": "first" } } }' > "$T/hook-data/workloads.json"
uv run berth check --config "$T/hook.yml"
```

Expected: `2 names can be served`. Then `uv run berth serve --config "$T/hook.yml"` in Berth's terminal. In the first one:

```zsh
hook() { curl -s http://127.0.0.1:18767/v1/state -H "Authorization: Bearer $(cat "$T/hook.token")" | python3 -c 'import json,sys; s=json.load(sys.stdin); print([(e["type"], e["reachable"], e["others"]) for e in s["engines"]], {k: [l["alias"] for l in s[k]] for k in ("loaded", "loading")})'; }
hooks() { for i in $(seq "$1"); do hook; sleep 0.3; done; }
```

| Step | Do | Expected |
|---|---|---|
| Load from outside | `ask first`, then `curl -s -X POST $O/admin/api/models/<second>/load -H "$K" & hooks 60; wait`, with a higher number when the load takes longer | From the start of the load until Berth has unloaded it, `<second>` is in `others`, with the `model_path` that oMLX gave in "Names and folders". Then `others` is `[]`. `first` is in `loaded` all the time and never in `others` |
| A load that Berth gives up | Add `start_timeout_s: 3` to `omlx` in `$T/hook.yml`, start Berth again, and with nothing in memory `ask first & hooks 60; wait`. Use a model that takes clearly longer than 3 s to load | `502` after 3 s. `first` is in `loading`, then `<first>` is in `others`, with no line in between that has it in neither, until Berth has unloaded it |
| Not running | Take the timeout out again, start Berth, `ask first`, stop the test oMLX with Ctrl-C, and `hook` | `others` is `[]`, and `first` is still in `loaded` |

Then stop Berth, and start it with `$T/berth.yml` again for what follows.

## 3. Drafting

**Ask the owner which models to use.** Berth changes settings here, but only in the test oMLX, which keeps them in `local/omlx-check`. It needs oMLX 0.8.8 or newer, a chat model in `$M` that takes a draft, and its draft in `$M` too: a DFlash draft, or an `_assistant` or `_mtp` draft for a model with the engine type `vlm`. `<target>`, `<draft>` and `<small>` are the names of the model, its draft, and an ordinary small chat model that is no draft. The pool has to hold the model and its draft together.

`omlx-models` shows what oMLX says of each model, without its other settings:

```zsh
omlx-models() { curl -s $O/admin/api/models -H "$K" | python3 -c 'import json,sys; [print({k: m.get(k) for k in ("id", "model_path", "loaded", "engine_type", "config_model_type", "is_dflash_draft", "dflash_compatible", "drafter_error")}, {k: v for k, v in (m.get("settings") or {}).items() if k in ("dflash_enabled", "dflash_draft_model", "vlm_mtp_enabled", "vlm_mtp_draft_model", "mtp_enabled", "specprefill_enabled")}) for m in json.load(sys.stdin)["models"]]'; }
```

Stop Berth, add `drafting` to `settings` in `$T/berth.yml`, start Berth again, and in its UI register `<target>` as `target` with two drafts: `<draft>` as `draft` and `<small>` as `wrong`. Then add three workloads for `target`: `plain`, `fast` with drafting on and the draft `draft`, and `bad` with drafting on and the draft `wrong`.

| Step | Do | Expected |
|---|---|---|
| What oMLX lists | `omlx-models` | The draft is listed, with `is_dflash_draft` true or a `config_model_type` that ends in `_assistant` or `_mtp`. Every model has `drafter_error`. Note whether `mtp_enabled` is on for `<target>`. If it is, turn it off on the test oMLX's own page before going on, after noting what `ask fast` says with it on |
| Plain | `ask plain`, then `omlx-models` and `state` | An answer. Both switches are off or missing, and `draft` is null in `state` |
| Drafting | `ask fast`, then `omlx-models`, `state` and oMLX's own log | An answer. Only the switch and draft of the one kind have changed, `drafter_error` is null, the log says that the draft was loaded, and `state` shows `draft`. Note the time of a long answer against `plain` |
| Its size | `inside`, against `size_bytes` in `state` | `actual_size` is not above it. Note whether `actual_size` grows with the draft at all |
| Back to plain | `ask plain`, then `omlx-models` | The model is loaded again, the switch is off, and the log shows no draft for that load |
| Switching under a running answer | `ask fast true 2000 &`, then at once `ask plain; wait`. Then the same the other way round | Both answers are complete. The settings change only after the first one has ended |
| A draft that does not fit | `ask bad` twice | `502` with a reason and no path in it, both times, and never an answer. `inside` shows no model |
| A draft that cannot be loaded | Only when `$M` is a folder made for the test: make `$M/broken-draft`, a copy of the draft with its weight file cut off, restart the test oMLX, register it as another draft and ask for it | `502`, saying that the engine loaded the model without its draft. `inside` shows no model. Note `drafter_error` in `omlx-models` if it can be caught |
| Changed by hand | With `plain` loaded, turn SpecPrefill on for `<target>` on the test oMLX's own page, with `<small>` as its draft. Wait a minute, look at `state`, unload `plain` and `ask plain`. Turn it off again | A problem under `engines`, then `502` with the reason, and an answer after it is off |

## 4. Engine options

Berth changes more settings here, again only in the test oMLX. Add `options` to `settings` in `$T/berth.yml` and start Berth again. On the test oMLX's own page set the context window of `<first>` to 9000, or less if the model's own context is shorter. Then add a workload `warm` for `first`, with these engine options:

```
max-context-window = 4000
turboquant-kv-enabled = true
```

`settings` below means the model's `settings` in `curl -s $O/admin/api/models -H "$K"`.

| Step | Do | Expected |
|---|---|---|
| Written | `ask warm`, then `settings`, `$T/data/omlx-settings.json` and oMLX's log | An answer. Both settings are as given, the file has 9000 as `before`, and nothing else has changed |
| Put back | `ask first`, then `settings` and the file | The model is loaded again. The context window is 9000, KV cache compression is off, and the file has no model |
| After a restart | `ask warm`, stop Berth, start it, `ask first`, then `settings` | As before: 9000 and off |
| By hand | `ask warm`, set the context window to 5000 on the test oMLX's own page, wait a minute, look at `state`, and `ask first` | A problem under `engines` that names `max-context-window`. After `ask first` it is still 5000 |
| A model with nothing saved | Give a workload of `<second>` the option `max-context-window = 4000`, ask for it, then for `second` | Two answers. `max_context_window` is 4000, then `null` |
| Unknown | Add `no-such-option = 1` to `warm` and save | Not saved: not an option that Berth offers for omlx. Changed on 2026-12-27: before, the edit was saved and the load failed with `502` |

### Request settings

What was seen is in [design.md](design.md), "Requests under a profile's name".

Delete `warm`. On the test oMLX's own page make a profile `mine` for `<first>`, with any temperature. Then add three workloads for `first`, each with one engine option: `brief` with `max-tokens = 20`, `calm` with `temperature = 0`, and `quiet` with `enable-thinking = false`, or `true` for a model that can think and does not by itself. In the first terminal:

```zsh
say() { curl -s $B/v1/chat/completions -H "$U" -d "{\"model\":\"$1\",\"messages\":[{\"role\":\"user\",\"content\":\"Count from one to fifty in words.\"}]}" | python3 -c 'import json,sys; a=json.load(sys.stdin); print(a.get("model"), (a.get("usage") or {}).get("completion_tokens"), a.get("error"))'; }
profiles() { curl -s $O/admin/api/models/<first>/profiles -H "$K" | python3 -c 'import json,sys; [print(p["name"], p["settings"]) for p in json.load(sys.stdin)["profiles"]]'; }
```

`say` gives no `max_tokens`, because a client's own would win. Count the loads in oMLX's log.

| Step | Do | Expected |
|---|---|---|
| One load | `say first; say brief; say calm; say quiet; say brief; say first`, then `state`, `profiles`, `settings` and `$T/data/omlx-profiles.json` | One load. Each answer has the name that was asked for, and `brief` stops at 20 tokens, `first` later. `state` has one load with these four names and `check`, whose `parallel` of 2 counts for all of them. There are three profiles `berth-…` beside `mine`, the file names the same three, and `settings` has no `max_tokens`, `temperature` or `enable_thinking` of Berth's |
| At the same time | `say first & say brief & wait` with `state` meanwhile | 2 in flight in one load, and `brief` stops at 20 tokens |
| How long the first one takes | Unload `first`, `say first`, then `ask brief` twice | Note both times to the first byte: the first one includes making or comparing the profile |
| An edit | `say first &`, then change `brief` to `max-tokens = 40`, `say brief; wait; sleep 3; profiles` | 40 tokens, and no other load. The profile with 20 is gone |
| Nobody needs it | Delete `calm`, `sleep 3; profiles`. Then stop Berth, take `quiet` out of `workloads.json`, start Berth, `sleep 5; profiles` | Each time the profile is gone. `mine` is as it was |
| By hand | `say brief`, delete its profile on oMLX's page, wait 3 s, `state; say brief` | A problem under `engines`, then 40 tokens, and no other load |
| Applied by hand | Apply the profile of `brief` to the model on oMLX's page, wait a minute, `state`. Then delete the workload `brief`, wait a minute, `state; profiles`. Then set the model's `max_tokens` back there, wait a minute, `state; profiles` | A problem that says what to set back. It stays, and so does the profile, until `max_tokens` is set back. Then both are gone, the profile up to a minute later. A `temperature` that was saved for the model stays gone |
| Model fallback | Turn `model_fallback` on in the test oMLX's settings, wait 15 s, `state; say brief; say first`. Turn it off, wait 15 s, `say brief; say first` | A problem, both answers right, and a load for each. After it is off, one more load at most, and no problem |
| A restart | `say brief`, stop the test oMLX, start it, `say brief` | 40 tokens. Berth loaded the model, so oMLX's log has a load call before the request |
| A load option too | Add a workload with `max-tokens = 20` and `turboquant-kv-enabled = true`, and ask for it and `brief` in turn | Berth asks before it saves that. The model is loaded for each, and each stops at its own number |

## 5. A new model

Berth empties oMLX for a new model only with the catalog source ([design.md](design.md), "Emptying oMLX for a new model"), so it also needs a test ModelHarbor service and agent with data of their own, which this page does not set up. They must not be the installed ones. On 2026-12-25 their models came from a small web server on the same Mac that answered like the model hub, so nothing was downloaded. `<new>` is a model whose files the test catalog has not put on its serving tier yet, and the test oMLX's `--model-dir` is that tier's library folder.

| Step | Do | Expected |
|---|---|---|
| A new model | With `first` loaded and idle, ask for `<new>` | `first` is unloaded, oMLX's log shows one new scan, and `<new>` answers. The next request for `first` loads it again beside `<new>` when both fit |
| While another answers | `ask first true 2000 &`, then ask for `<new>`, and look at `state` | The answer from `first` is complete. Until then `<new>` shows `waits_for` in `state` |
| Beside a resident model | Mark `first` resident, then ask for another new model | `502` with the reason, and nothing is unloaded |
| Not in oMLX's folders | Start the test oMLX with only one of the catalog's two folders as `--model-dir`, `mlx-views` for example, with `first` a model in it and `<new>` one in the other. Load `first`, and ask for `<new>` twice | `502` both times. `first` is unloaded for the first request only |

## 6. Clean up

Stop the test oMLX with Ctrl-C. The test wrote only to `local/omlx-check` (and `$M/broken` and `$M/broken-draft`, if made), which can be deleted. The installed oMLX was not touched.

A test oMLX also writes one small file in `~/.omlx/bin` at each start, wherever its data is. What was seen goes into [design.md](design.md), "What oMLX does", and what it settles leaves [plan.md](plan.md), "Unverified".

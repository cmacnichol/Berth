# Pilot through the LLM gateway

A check by hand on a real inference host: one chat model through the LLM gateway, embeddings and rerank straight from Berth, and the way back to the earlier routing ([issue 13](https://github.com/cmacnichol/Berth/issues/13)). It comes before the first release.

**Nobody has run it yet, and the owner has not approved it.** The owner decided on 2026-12-25 what it is: one chat model, on a route without a cloud fallback.

What the gateway is expected to do was seen with a throwaway one of the same version ([design.md](design.md), "What the LLM gateway does with Berth's answers"). Anything else than what is expected here is a finding: write it down. Go back at once (section 8) when a prompt has left the network, when a client other than the pilot's gets errors, or when a model's files are gone that Berth uses.

| Criterion of issue 13 | Steps |
|---|---|
| Chat completions and responses through the gateway, warm requests | 2.1 to 2.5 |
| A workload changed in Berth's UI | 2.6, 2.7 |
| Embeddings and rerank straight from Berth | 3.1 to 3.4 |
| A copy in progress, the hold limit and a later try, a refusal | 4.1 to 4.4 |
| Catalog outage | 4.5 to 4.7 |
| Guard and release | 4.8, 4.9 |
| Both engine kinds, memory contention | 5.1 to 5.5 |
| Key boundaries | 6.1 to 6.5 |
| Nothing kept of prompts | 6.6 to 6.9 |
| A stopped request and a reserved host (issue 147) | 7.1 to 7.4 |
| Back to the earlier routing | 2.2 and section 8 |
| Record | "Results" |

## Before it starts

All of this has to be true:

- **The catalog runs in production.** ModelHarbor's service has its first deployment behind it (its [issue 346](https://github.com/cmacnichol/ModelHarbor/issues/346)), and its agent on the inference host reaches it: Berth's State page has no notice about the catalog.
- **The checks on macOS are done** ([issue 28](https://github.com/cmacnichol/Berth/issues/28)), with the start at boot.
- **Berth's release candidate is installed** on the inference host, and has answered there without the gateway.
- **The gateway has the version that was tried.** If not, run `tests/gateway_trial.py` with its version first.
- **The way back is there**: the earlier route is written down, what served it still runs, and the build of Berth from before is still installed.

## Ask the owner first

Each of these needs a yes of its own, before the pilot starts:

- **The pilot itself, and when.** It takes memory and graphics time from what the host serves, and unloads idle models.
- **The gateway**: a provider for Berth, a key and a route for the pilot, and turning Berth off for its other keys. **First a dump of the gateway's database that has been restored once, to a test database.**
- **Berth's keys**: a key for the gateway, and one for the direct clients.
- **Berth's entries**: the workloads below. They are removed afterwards.
- **The firewall**, if the gateway's host or the client cannot reach Berth yet.
- **The catalog**: stopping its agent for some minutes, and one model that may be copied to the serving tier and removed from it.
- **oMLX**, if it is to take part: section 5. Berth has to be its only client, so whatever calls it directly stops working for that time.
- **The models**, and anything that has to be downloaded.

Every prompt here is made up. Nobody else's requests go over the pilot's route.

## 1. Set up

The commands are for bash or zsh, in the repository's folder, on a computer that may reach both the gateway and Berth. `local/` is ignored by Git. The keys are typed in, and end up in files that only you can read, not on a command line.

```sh
umask 077; export T="$PWD/local/gateway-pilot" G=https://gateway.example.lan B=http://ai-01.example.lan:8080; mkdir -p "$T"
key() { printf '%s key: ' "$1"; read -rs v; printf 'Authorization: Bearer %s\n' "$v" > "$T/$1.header"; unset v; echo; }
```

**On the gateway**, by its operator:

1. Write down the route and the provider that serve the model today, with every fallback, and each key that uses them.
2. Make the dump, and restore it to a test database.
3. Add Berth as a custom provider of the kind for OpenAI, with the address `<Berth>/v1`, and the models `pilot-chat` and `pilot-gone` entered by hand. **Berth has to accept the key before the provider gets it**: after one `401` the gateway leaves a model out for 5 minutes.
4. Make a key for the pilot. **Turn its recording and its Autofix off**: recording is on for a new key. Turn every provider but Berth off for it.
5. Point the key's default route at `pilot-chat`, **without a fallback**.
6. Turn Berth off for every other key. The gateway turned it on for all of them in step 3. A provider that is added later is on for the pilot's key too.

**In Berth**, on its pages. Export the entries first ("Backup").

| Workload | Leads to | Settings |
|---|---|---|
| `pilot-chat` | A chat model in GGUF format, on the serving tier | One request in parallel, not resident |
| `pilot-other` | Another chat model, so large that the two do not fit in the memory budget together | The same |
| `pilot-embed`, `pilot-rerank` | An embedding model and a rerank model | Their `task` |

You also need the names of these models. No workload may lead to them, so call them by their alias:

- `<copy>`: a model that is only on a ready tier, large enough that its copy takes over 2 minutes. An engine type has to be chosen for it, or a default engine for its format.
- `<refused>`: a model that can never fit in the budget, or one that the catalog refuses, such as a retired one.
- `<idle>`: a small model on the serving tier that may be removed from it.

**In the first terminal.** Give the pilot's key of the gateway, Berth's inference key for direct clients, and Berth's admin key:

```sh
key gateway; key berth; key admin; export MARK="pilot-$(openssl rand -hex 6)"; echo "$MARK"
```

```sh
ask() { local u="$G" f; [ "$1" = berth ] && u="$B"; f=$(mktemp "$T/answer.XXXXXX"); curl -sN -o "$f" -D "$f.head" -w "$1 $2: %{http_code}, first byte %{time_starttransfer} s, total %{time_total} s\n" "$u/v1/${5:-chat/completions}" -H @"$T/$1.header" -H 'Content-Type: application/json' -d "{\"model\":\"$2\",\"stream\":${3:-true},\"max_tokens\":${4:-100},\"messages\":[{\"role\":\"user\",\"content\":\"$MARK. Count from one to two hundred in words.\"}]}"; grep -i '^retry-after' "$f.head"; grep -oE '"(model|code|message|type)": ?"[^"]*"' "$f" | sort -u | head -n 6; tail -c 40 "$f" | tr -d '\n'; echo; }
state() { curl -s "$B/api/v1/state" -H @"$T/admin.header" | python3 -c 'import json,sys; s=json.load(sys.stdin); [print(l["names"], l["alias"], l["engine"], l["phase"], "in flight", l["in_flight"], "queued", l["queued"], "GB", round(l["size_bytes"]/1e9, 1), "measured", l["measured"], "loading_s", l["times"]["loading_s"], l["waits_for"] or "") for l in s["loads"]]; print("failed", s["failed"], "rejected", s["rejected"], "catalog", s["catalog"], "reservation", s["reservation"]); [print(e["at"], e["text"]) for e in s["events"][:5]]'; }
```

`ask gateway auto` goes over the pilot's route, `ask berth pilot-chat` straight to Berth. A third word `false` asks for an answer that is not streamed, a fourth is the most tokens. **A `200` from the gateway proves nothing by itself**: look at the `model` it prints. `manifest` there means that the gateway answered itself, with an error as the text.

## 2. Through the gateway

| Step | Do | Expected |
|---|---|---|
| 2.1 Cold | `state`, then `ask gateway auto` | Before: no load of `pilot-chat`. Then `200` with the model `pilot-chat`, ending in `[DONE]`. Note the time to the first byte |
| 2.2 Back and forth | Set the gateway's route back to what it was, ask with a client of that route, then set the pilot's route again and repeat 2.1 | Both answer, each from the right model. Go on only when this works |
| 2.3 Warm | `ask gateway auto`, then `ask berth pilot-chat` | Both without a pause. Note how much later the first byte comes through the gateway |
| 2.4 Not streamed, cold | Unload the model on Berth's State page, then `ask gateway auto false 400` | `200`. The load and the whole answer have to be done within the gateway's 180 s. Note the total |
| 2.5 Queue | `for i in 1 2 3; do ask gateway auto true 400 & done; sleep 5; state; wait` | One in flight, two queued, and three whole answers. **Not more than a few**: the gateway takes 10 requests at once by default, for all its clients together |
| 2.6 Another model | `ask gateway auto true 2000 &`, then point `pilot-chat` at an MLX model in Berth's UI, `ask gateway auto; wait; state` | The first answer is whole and from the old model. The second comes from the new one, on the other engine. Nothing was changed on the gateway |
| 2.7 Another setting | Change only the context length of `pilot-chat`, `ask gateway auto; state` | A new load of the same model. No copy |
| 2.8 Responses | `curl -s $G/v1/responses -H @"$T/gateway.header" -H 'Content-Type: application/json' -d "{\"model\":\"auto\",\"input\":\"$MARK. Say hello.\"}"` | `200`, with `output`. Berth sees a request to `/v1/chat/completions` |
| 2.9 A long prompt | Send a prompt of several thousand tokens through the gateway, streamed, that the engine reads for over 15 s | A whole answer. A `502` after 15 s means that the engine sends no pings ([configuration.md](configuration.md), "The `llama-server` support profile") |
| 2.10 The client leaves | `ask gateway auto true 2000`, stopped with Ctrl-C after 5 s, then `state` | Nothing in flight within 2 s |

## 3. Straight from Berth

| Step | Do | Expected |
|---|---|---|
| 3.1 Embeddings | `curl -s $B/v1/embeddings -H @"$T/berth.header" -H 'Content-Type: application/json' -d "{\"model\":\"pilot-embed\",\"input\":\"$MARK\"}" \| cut -c1-300` | A vector, and the model `pilot-embed` |
| 3.2 Rerank | `curl -s $B/v1/rerank -H @"$T/berth.header" -H 'Content-Type: application/json' -d "{\"model\":\"pilot-rerank\",\"query\":\"$MARK fruit\",\"documents\":[\"an apple\",\"a car\"]}"` | A score for each. That of the apple is higher |
| 3.3 The wrong task | `ask berth pilot-embed` | `400` with `wrong_task` |
| 3.4 A name that is not there | `ask berth pilot-gone`, then `ask gateway <provider>/pilot-gone` | `404` with `model_not_found` both times. The gateway passes it on |

## 4. The catalog

| Step | Do | Expected |
|---|---|---|
| 4.1 A copy in progress | Enter `<copy>` as a model of the provider on the gateway. `ask gateway <provider>/<copy> & ask berth <copy> & sleep 20; state` | The load is `preparing`, on the State page with its progress. `pilot-chat` still answers meanwhile |
| 4.2 The hold limit | Wait for both | After 120 s `503` twice. Straight from Berth with `model_not_ready`, a message about the files, and `Retry-After`. Through the gateway with neither |
| 4.3 A later try | When `state` no longer shows `preparing`, `ask gateway <provider>/<copy>` | `200`, without a second copy |
| 4.4 A refusal | `ask berth <refused>`, and through the gateway as in 4.1 | `503` at once. From Berth with `model_unavailable`, the reason and no `Retry-After`. Through the gateway without the reason: it is in Berth's log |
| 4.5 Outage, loaded | With `pilot-chat` loaded, stop the catalog's agent on the inference host. `ask gateway auto; state` | An answer as fast as in 2.3. `catalog` in state says that it does not answer |
| 4.6 Outage, not loaded | `ask gateway <provider>/pilot-other` after entering it there, or `ask berth pilot-other` | It loads from the files that the last inventory names |
| 4.7 Outage, a copy needed | `ask berth` with a model that is not on the serving tier. Then start the agent again and look at `state` | `503`. Afterwards the catalog answers, and no file is missing |
| 4.8 Guard | `ask gateway auto true 2000 &`, and meanwhile ask the catalog to take the model of `pilot-chat` off the serving tier. The same again when nothing is in flight | The catalog refuses or waits, both times: the workload leads to the model. The answer is whole |
| 4.9 Release | `ask berth <idle>`, wait for the end, and ask the catalog to take `<idle>` off the serving tier. Then `state`, and `ask berth <idle>` again | Berth unloads it, and an event says that it was for the catalog. Only then are the files gone. The last request brings them back with a copy |

## 5. Engines and memory

| Step | Do | Expected |
|---|---|---|
| 5.1 Each one-model engine | Point `pilot-chat` at a model on each engine of the host config in turn, and repeat 2.1, 2.3 and 2.10 | The same results. Note the engine's version, from the State page |
| 5.2 oMLX | Only with the owner's yes, and once nothing else calls it: the same with a model on oMLX, and 2.4 again | The same. `engines` in state has no `problems` |
| 5.3 Not enough room | `ask gateway auto true 2000 & sleep 3; ask berth pilot-other; wait; state` | The first answer is whole. Only then is its model unloaded, and `pilot-other` loads. Never both |
| 5.4 Not enough free memory | Only where `memory.keep_free_gb` is set, and another program can take the memory: load a large model there, then `ask berth pilot-other & sleep 10; state; wait` | The load waits and says for what. It goes on when the other program has given the memory back, or the client gets `503` with `model_not_ready` |
| 5.5 The numbers | For each model that was used: `state` with nothing in flight, and after a long prompt | Note the size of the files, what is reserved, what was measured, and the context length. If more was measured than reserved, `overhead_factor` or `overhead_gb` is too low |

## 6. Keys, and what is kept

| Step | Do | Expected |
|---|---|---|
| 6.1 A wrong key | `key wrong`, with a made-up key. `ask wrong auto` asks the gateway with it, and `G=$B ask wrong pilot-chat` asks Berth | From Berth `401`. From the gateway `401`, or a `200` with the model `manifest`. Never let the gateway ask Berth with a wrong key: "Set up", step 3 |
| 6.2 An inference key is no admin key | `curl -s -o /dev/null -w '%{http_code}\n' $B/api/v1/state -H @"$T/berth.header"` | `401` |
| 6.3 Another key of the gateway | With a key for which Berth is turned off, ask for `<provider>/pilot-chat` | `200` with the model `manifest`: the gateway says that the model is not available. Nothing arrives at Berth |
| 6.4 The pilot's key goes nowhere else | `ask gateway <another provider>/<its model>` | The same. Berth is the only provider of this key |
| 6.5 From elsewhere | From a computer that the firewall does not admit: Berth's port. From one that it admits: the port of the hooks and those of the engines | No connection to any of them |
| 6.6 The logs | Search for `$MARK` in Berth's log, in the catalog's agent's, in the gateway's, and in those of the engines that write one | Nothing. The marker was in every prompt, also in those that failed |
| 6.7 The gateway's records | In the list of requests on the gateway's pages, and in its database, look at the pilot's key: `SELECT count(*), count(recording_key) FROM agent_messages WHERE agent_name = '<the pilot's key>'` | The second number is 0. A search for the marker would find nothing either way, because the records are encrypted |
| 6.8 Autofix | The gateway's log after 3.4 | It says that Autofix was skipped for this key |
| 6.9 Names in the log | Berth's log at `debug`, only if the keys have [names of clients](configuration.md#keys-that-berth-keeps). Turn `debug` off again | Requests over the gateway have the gateway's name, and the direct ones the other |

## 7. A stopped request and a reserved host

Only while nobody else uses the host.

| Step | Do | Expected |
|---|---|---|
| 7.1 Stopped before the answer | `ask gateway auto false 2000`, and press "Stop" beside it on the State page | `400` with `request_stopped` at once. No second request arrives at Berth |
| 7.2 Stopped in the answer | `ask gateway auto true 2000`, stopped after some text | The answer ends with an error `stream_interrupted`, without `[DONE]` |
| 7.3 Reserved | `curl -s $B/api/v1/reservation -H @"$T/admin.header" -d '{"for":"the pilot","seconds":60}' > /dev/null; ask gateway auto; ask berth pilot-chat` | `503` at once, both times. From Berth with `host_reserved` and `Retry-After` |
| 7.4 Afterwards | `curl -s -X DELETE $B/api/v1/reservation -H @"$T/admin.header"; ask gateway auto` | An answer. The gateway did not take Berth out of use |

## 8. Back to the earlier routing

In this order. After each step the one before it can still be taken back.

1. **Set the gateway's routes back** to what was written down in "Set up", and ask with a client of each. From here on nobody depends on Berth.
2. **Turn the provider off** for the pilot's key, delete that key, then delete the provider.
3. **Look at the other keys**: each has the providers and routes it had before.
4. **Berth's entries**: delete the four workloads, or import the export from "Set up". An import replaces every entry, so export again first if somebody else has edited since.
5. **Berth's keys**: remove the gateway's key on the web UI's Keys page. It counts at once.
6. **oMLX**, if it took part: back to the address it had, with its direct clients. Take it out of Berth's host config first, because Berth unloads what others load there.
7. **Berth itself**, only if the pilot failed because of it: [configuration.md](configuration.md), "Go back".
8. **On the client**: `rm -r "$T"`. It holds the keys.

The dump of the gateway's database is for the case that steps 1 to 3 do not bring back what was there. Restoring it loses every request, key and change since, so it needs the owner's yes again.

## Results

Date, versions of Berth, the gateway, ModelHarbor and its agent, macOS and each engine:

| Step | Status | First byte, total | Engine and model | What happened | As expected |
|---|---|---|---|---|---|
| 2.1 | | | | | |
| … | | | | | |

| Model | Engine | Context length | Files | Reserved | Measured | Load time |
|---|---|---|---|---|---|---|
| | | | | | | |

- **Findings**, each with an issue:
- **Went back to the earlier routing on**, and the answer of each client there:
- **What still has to be checked before production**:
- **The owner's decision**:

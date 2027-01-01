# Demo of the web UI

A Berth with made-up models, to look at the web UI and try every page without an engine, a model or a catalog. One command starts it and Ctrl-C removes it. It takes a few hundred MB of memory and almost no disk space.

The Berth is the real one, with the real management API and scheduler. Around it are the fake engines and the fake catalog of the tests. So the demo shows how the UI behaves, and says nothing about real engines: for that there are [smoke-test.md](smoke-test.md), [omlx-check.md](omlx-check.md) and [mlx-serve-check.md](mlx-serve-check.md).

Run on Windows on 2026-12-24, in a Chromium browser. Not run on macOS or Linux yet.

## Start and stop

In the repository's folder:

```powershell
uv run python tests/demo_berth.py
```

Open <http://127.0.0.1:18100> and sign in with the admin key `demo-admin-key`. After about 20 s the first models are loaded.

Ctrl-C stops it. All its files, your edits included, are in a temporary folder `berth-demo-...` that is deleted then, so each start has the same data. If the demo is killed instead, its engines end by themselves and the folder stays: delete it by hand.

Everything listens on `127.0.0.1`. The keys are fixed and public, so do not make the demo reachable from elsewhere.

| Option | What it does |
|---|---|
| `--catalog` | Takes the models from a catalog instead of the local model source |
| `--trouble` | oMLX and the catalog come and go, and the GPU limit is too low: see "Trouble" |
| `--sign-in` | Adds a made-up OpenID Connect provider, which signs everybody in at once as `robin`. It is in the host config, so the Settings page shows it without letting it be changed. Open the demo as `localhost` then |
| `--quiet` | Sends no requests. Only the models that are kept loaded are, `search-embeddings` and `vision` |
| `--port 18200` | Uses this port and the 39 above it, instead of 18100 |
| `--ask NAME` | Sends one request to the demo that runs, and prints the status. With `--wait 20` the answer takes 20 s. With `--stream` too it is streamed, in five parts over that time. Only `llama-server` does that here, and only for chat |

Two demos can run at once on different ports. Open one as `127.0.0.1` and the other as `localhost`: a browser keeps one session for each host name, whatever the port.

## What you see

The host has a memory budget of 110 GB, 40 GB of it as the memory pool of oMLX. At the start the demo asks once for `damaged`, `vision`, `search-rerank`, `summaries` and `quick-answers`. Then two clients go on asking for `coding`, one for `code-review` and two for `chat`.

The fake engines say how many tokens an answer had only when it is streamed and the client asks for the number. The demo's clients for `coding` and `chat` do, and so do the first requests for `vision`, `summaries` and `quick-answers`. So "Recent requests" on State has token counts for these, and "Not known" for `code-review`, whose answers are not streamed, and for `--ask`. The loads of those that were counted show "Output tokens/s", and the Usage page adds the counts up and says how many requests had none. The demo keeps its usage totals only as long as it runs, so every time range there shows the same requests.

| Workload | Model | What it shows |
|---|---|---|
| `coding`, `code-review` | `qwen3-coder-30b-q5` | Names that share one load, with a draft. Always two requests in flight and often one in the queue. State lists the two: the answers for `coding` are streamed and have a last output, those for `code-review` are not. Settings from the model default |
| `deep-think` | `llama-3.3-70b-q4` | A split model that fits only when most others are evicted. Nobody asks for it by itself |
| `vision` | `gemma-3-27b-q4` | A model with a projector, kept loaded when possible. When `deep-think` needs its room it goes too, and State says under "Not loaded now" why it is not back |
| `quick-answers` | `phi-4-14b-q4` | Engine options. The engine gives a shorter context length than the profile asks for |
| `search-embeddings` | `minilm-l6-f16` | A resident model, for embeddings, that takes more memory than is reserved for it. State says that it is never unloaded for idleness |
| `search-rerank` | `bge-reranker-v2-m3-q8` | Rerank |
| `chat`, `chat-no-thinking` | `qwen3-30b-a3b-4bit` | Two workloads on oMLX that switch one model back and forth. They differ only in thinking, but the model has a draft, and then that needs another load |
| `summaries` | `gemma-3-12b-4bit` | A stated memory size, and unloading after 5 minutes idle. State shows the time that is left |
| `long-embeddings` | `qwen3-embedding-4b-4bit` | Embeddings on oMLX. Not loaded until asked for |
| `pictures` | `flux-schnell-4bit` | Images on `mlx-serve`. Not loaded until asked for |
| `damaged` | `damaged-7b-q4` | A load that fails. State shows why and when |
| `too-large` | `mixtral-8x22b-q3` | Unavailable: larger than the memory budget |
| `moved` | `moved-13b-q4` | Unavailable: its file is not there |
| `old-chat` | `removed-7b-q4` | Unavailable: its model is not registered, but still has a model default |

Two models are in the model folders and not registered, to try "Register a model": `not-registered/mistral-small-24b-q4.gguf` and `smollm3-3b-4bit`. The file chooser also has a split model, a file that it does not show, and a link that leads out of the model folders.

The names are like those of real models, and the sizes are about right for them. The files are empty. They only say that they have their size, so they need a disk that can leave out holes (NTFS, APFS, ext4).

The versions of the engines on the State page are made up. That of Berth is real, and so is what the blocked options were read from. `mlx-serve-images` has none until `pictures` is loaded.

Two numbers on the State page are real: "Measured memory" of the engines that Berth starts, which is the few MB of a fake engine (also in a measurement), and the free memory of the host. What oMLX says about its memory is made up. The host config has no `keep_free_gb`, because Berth would then hold loads back by the memory that this computer really has free.

## Things to try

- **Draining and evicting**: ask for the largest model. `coding` is always busy, so `deep-think` waits 30 s, then `coding` gets no new requests, ends its running ones and is evicted. Once `deep-think` has answered, `coding` comes back the same way.

  ```powershell
  uv run python tests/demo_berth.py --ask deep-think --wait 20
  ```

- **An answer that takes long**: ask for one whose output pauses. State shows under `vision` how long it has been running, and "Last output" goes up to 30 s between the parts, although the engine sends comments all the time.

  ```powershell
  uv run python tests/demo_berth.py --ask vision --wait 150 --stream
  ```

- **Load a model without a request**: "Load" on `long-embeddings` under Workloads. "Load" on `deep-think` waits as above, and State shows how long it has waited and then been loading, and offers "Cancel load" until it loads. "Load" on `damaged` fails, and State says why.
- **Recent events**: at the end of the State page. After the start they say which models were loaded and that `damaged` failed. After "Draining and evicting" they say for which load each model had to go. "Load" on `damaged` again counts up in the lines that are there.
- **Usage totals**: on the Usage page, tick "Client" or "Requested model" under "Keep apart", and choose another step. All requests of the demo come from one client, `unnamed`.
- **Stop a running request**: "Stop" beside a request of `code-review`. Berth asks first. The answers for it are not streamed, so the line says that the engine may still work on it, until its place is free. One of `coding` with output is gone at once. Or ask for `vision` as above and stop that: the command says that the answer broke off.
- **Measure how fast a name answers**: "Measure" on `summaries` and `vision`, one after the other, then compare them under Measurements. The fake engines have made-up speeds, slower for a larger model. `chat` and `coding` are busy, so they wait for their turn, and the result says that there were other requests. "Measure" on `deep-think` waits as "Load" does, which leaves time for "Cancel". On `damaged` it ends with the reason. `search-embeddings` has no such button. Its model has one under Models, because here only the workload says that it is for embeddings.
- **Find a name**: type `qwen` in the search box under Workloads, choose a task or an engine too, and go on typing while a load changes. "Copy" beside a name puts it on the clipboard.
- **Unload or reload a busy model**: "Unload" on `coding`. It waits for the requests in flight and can be cancelled.
- **Unload an idle model**: "Unload" on `vision`. It stays away until asked for again, with `--ask vision`.
- **Reserve the host**, as a program that times models does. For 60 s the clients of the demo are refused, and State shows for whom:

  ```powershell
  Invoke-RestMethod -Method Post http://127.0.0.1:18100/api/v1/reservation -Headers @{Authorization='Bearer demo-admin-key'} -Body '{"for":"a test","seconds":60}'
  ```

  "End reservation" on State ends it before that. Unload `search-embeddings` meanwhile: it comes back afterwards.
- **Register a model**: choose `mistral-small-24b-q4.gguf`, then create a workload for it.
- **An edit that affects others**: set the memory size of `search-embeddings` to 20 GB. Berth asks first, because `deep-think` would become unavailable.
- **An edit by someone else**: open one workload in two tabs, save it in the first and then in the second.
- **Engines**: under Engines, add one of type `llama-server` with the program `llama-server-new` and free ports, such as 18280-18285. Give it ports of another engine first: Berth refuses that and says why. Change an option of `llama-server` while `coding` is busy: its requests go on, and the next ones get a new load. The address of `omlx` cannot be changed while it has a model.
- **Custom options**: `mlx-serve-images` and the workload `deep-think` have one from the file on the host. The pages show its name, that it comes from there, and that Berth does not support it.
- **Export and import**: export, delete a workload, import the file.

## With a catalog

`--catalog` has the same models, without `moved-13b-q4`. The Models page then has no files to register, and shows whether a model is on the serving tier.

- `phi-4-14b-q4` and `llama-3.3-70b-q4` are not on the serving tier. The first request has them copied, at 0.5 GB/s: about 20 s for `quick-answers` at the start. `deep-think` takes 85 s.
- "Load" on `deep-think` shows the progress of the copy under State, and can be cancelled there until the copy is done and the model starts to load.
- `damaged-7b-q4` is retired, so the catalog refuses it. The recent events have its reason.
- `gemma-3-12b-4bit` has its engine suggested in the catalog. `mlx-serve` is set to Denied there for it, and for the draft of `qwen3-30b-a3b-4bit`.
- After a minute `gemma-3-27b-q4` has another revision, so the load that `vision` has is outdated.

## Trouble

With `--trouble` the memory budget is above a made-up GPU limit of macOS, and oMLX has an idle timeout of its own. Berth warns about both. And this repeats every 90 s:

1. 30 s in order.
2. 30 s with a model in oMLX that Berth did not load and somebody uses.
3. 30 s in which oMLX does not answer, so its loads are not known, and neither does the catalog's service.

The recent events on the State page count how often oMLX has come and gone, each time in the same lines.

## Changing the data

The data is in [tests/demo_berth.py](../tests/demo_berth.py): `GGUF_FILES` and `MLX_FILES` (sizes), `MODELS`, `MODEL_DEFAULTS`, `WORKLOADS`, and `BUSY` and `ONCE` (requests). [tests/demo_engine.py](../tests/demo_engine.py) says which model behaves in a special way. `tests/test_demo.py` checks that the data can be served as this page says, and that every workload and model is named here.

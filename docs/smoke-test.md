# Smoke test

Checks by hand that Berth loads a real model, streams, reuses the load, unloads and stops cleanly. It takes about five minutes and needs a `llama-server` program and one GGUF chat model that are already on this machine. Nothing is downloaded, and Berth listens on `127.0.0.1` only.

The commands are for PowerShell 7, run in the repository's folder; those for zsh and bash are under "The same in zsh or bash". `local/` is ignored by Git.

## 1. Set up

Set these two to your own paths:

```powershell
$program = "C:\path\to\llama-server.exe"
```

```powershell
$model = "C:\path\to\models\chat-model.gguf"
```

Write the four files:

```powershell
$smoke = "$PWD\local\smoke"; New-Item -ItemType Directory -Force "$smoke\data" | Out-Null
"smoke-inference-key" | Set-Content "$smoke\inference.keys"
"smoke-admin-key" | Set-Content "$smoke\admin.key"
@"
listen: 127.0.0.1:18080
keys:
  inference_file: '$smoke\inference.keys'
  admin_file: '$smoke\admin.key'
memory: { budget_gb: 100 }
data_dir: '$smoke\data'
models:
  folders: ['$(Split-Path $model)']
  default_engine: { gguf: llama-server }
engines:
  llama-server:
    type: llama-server
    program: '"$program"'
    options: { cache-ram: 1024 }
    ports: 19100-19109
    formats: [gguf]
    overhead_factor: 1.2
    settings: [task, context_length, parallel, idle_unload_s, keep_loaded, memory_gb]
    context_length: { default: 4096, max: 8192 }
"@ | Set-Content "$smoke\berth.yml"
@{
  version = 1
  models = @{ "smoke-model" = @{ format = "gguf"; files = @{ model = $model } } }
  workloads = @{ "smoke-chat" = @{ alias = "smoke-model" } }
} | ConvertTo-Json -Depth 6 | Set-Content "$smoke\data\workloads.json"
```

The budget is far above what one model needs, so that this test does not depend on the size. Check that the machine has the memory free.

```powershell
uv run berth check --config local/smoke/berth.yml
```

Expected: a line for `smoke-chat` and one for `smoke-model`, then `2 names can be served`.

## 2. Serve

```powershell
uv run berth serve --config local/smoke/berth.yml
```

Expected: `listening on 127.0.0.1 port 18080`, and no `llama-server` process yet. Leave it running and open a second terminal in the same folder:

```powershell
$user = "Authorization: Bearer smoke-inference-key"; $admin = "Authorization: Bearer smoke-admin-key"; $berth = "http://127.0.0.1:18080"
```

```powershell
'{"model":"smoke-chat","stream":true,"max_tokens":300,"messages":[{"role":"user","content":"Count from one to fifty in words."}]}' | Set-Content local/smoke/chat.json
```

| Step | Run | Expected |
|---|---|---|
| Model list | `curl.exe -s $berth/v1/models -H $user` | `smoke-chat` and `smoke-model`, both `"ready": true` and `"load": "unloaded"` |
| Cold load | `curl.exe -N $berth/v1/chat/completions -H $user -d "@local/smoke/chat.json"` | A pause while the model loads, then `data:` lines one by one, ending in `data: [DONE]`. The `model` in them is `smoke-chat`, the name the request asked for |
| Warm reuse | The same again | The answer starts without the pause |
| State | `curl.exe -s $berth/api/v1/state -H $admin` | One load, `"phase": "loaded"`, with both names |
| Wrong key | `curl.exe -s $berth/api/v1/state -H $user` | An error with `"code": "invalid_api_key"` |
| Wrong task | `curl.exe -s $berth/v1/embeddings -H $user -d "@local/smoke/chat.json"` | An error with `"code": "wrong_task"` |
| Unload | `curl.exe -s -X POST $berth/api/v1/loads/<id>/unload -H $admin`, with the `id` from state | The load, `unloading`. State then has no loads, and the `llama-server` process is gone |

## 3. The web UI

Open `http://127.0.0.1:18080` in a browser. To see the pages with many models, and with loads that fail or wait, use the [demo](demo.md).

| Step | Do | Expected |
|---|---|---|
| Wrong key | Sign in with `smoke-inference-key` | "That is not the admin key." |
| Sign in | Use `smoke-admin-key` | The State page, with the memory budget |
| Create | Under Workloads, make `smoke-two` for `smoke-model` with 2 requests at once | It is listed with its engine, settings and memory size |
| Load | Unload what is loaded under State, then choose Load beside `smoke-chat` under Workloads | The page says that the load has begun, and `smoke-chat` shows "Loading", then "Loaded" |
| Measure | Choose Measure beside `smoke-chat`, then open Measurements | After a while a result with a speed for the prompt and the answer. Measured again, it says "Was loaded already", and the speeds are about the same |
| Find and copy | Type `CHAT` in the search box under Workloads, choose Copy beside `smoke-chat`, then paste it somewhere | Only `smoke-chat` is listed, as one of all workloads. Its name is pasted |
| Generate a key | Under Keys, choose Copy beside the generated key, enter the client `smoke-app` and choose Add key. Ask for `GET /v1/models` with what was copied. Then open State and go back to Keys | The key stays at the top after it is added, and works. After coming back it is gone, and the form has another one |
| Unload while busy | Run the chat request, and choose Unload under State while it streams | The load says how many requests it waits for and offers to cancel. The answer still ends in `data: [DONE]` |
| Ask first | Under Models, delete `smoke-model` | Berth names the two workloads that would become unavailable. Cancel |
| Keyboard | Do one of these with Tab, Enter and Escape only | The focus is always visible and never lost |

## 4. Stop

Run the chat request once more, and press Ctrl-C in the first terminal while it streams.

Expected: the answer still ends in `data: [DONE]`, then Berth prints `stopped`. A second Ctrl-C would cut the answer off, and so does Berth after 30 s: where the whole answer takes about that long, as with a large model on the CPU, lower `max_tokens` in the request first. Nothing is left:

```powershell
Get-CimInstance Win32_Process -Filter "Name = 'llama-server.exe'" | Where-Object CommandLine -Match "--alias smoke-model"
```

## The same in zsh or bash

For macOS and Linux. The steps and what to expect are as above. In bash, run on 2026-12-24 on Ubuntu 24.04 with llama.cpp's own build b13683; the UI steps with Playwright in Firefox, which ran on Windows and reached Berth through an SSH tunnel. A very small model may end its answer before the steps that need a running one: add `"ignore_eos":true` to the request. In zsh, run on 2026-12-22 on macOS 27.2 with Homebrew's `llama-server`; the UI steps also with Playwright, in Chromium, Firefox and WebKit. In Playwright's WebKit, Tab reached links and buttons only with Option held.

```zsh
program=/opt/homebrew/bin/llama-server; model=/path/to/models/chat-model.gguf; folder=$(dirname "$model")
```

For a model in the Hugging Face cache, `folder` is the repository's folder, `models--<owner>--<name>` ([configuration.md](configuration.md)).

```zsh
smoke="$PWD/local/smoke"; mkdir -p "$smoke/data"; umask 077
echo smoke-inference-key > "$smoke/inference.keys"; echo smoke-admin-key > "$smoke/admin.key"
cat > "$smoke/berth.yml" <<YML
listen: 127.0.0.1:18080
keys: { inference_file: '$smoke/inference.keys', admin_file: '$smoke/admin.key' }
memory: { budget_gb: 100 }
data_dir: '$smoke/data'
models: { folders: ['$folder'], default_engine: { gguf: llama-server } }
engines:
  llama-server:
    type: llama-server
    program: '$program'
    options: { cache-ram: 1024 }
    ports: 19100-19109
    formats: [gguf]
    overhead_factor: 1.2
    settings: [task, context_length, parallel, idle_unload_s, keep_loaded, memory_gb]
    context_length: { default: 4096, max: 8192 }
YML
cat > "$smoke/data/workloads.json" <<JSON
{ "version": 1,
  "models": { "smoke-model": { "format": "gguf", "files": { "model": "$model" } } },
  "workloads": { "smoke-chat": { "alias": "smoke-model" } } }
JSON
echo '{"model":"smoke-chat","stream":true,"max_tokens":300,"messages":[{"role":"user","content":"Count from one to fifty in words."}]}' > "$smoke/chat.json"
uv run berth check --config local/smoke/berth.yml
```

`uv run berth serve --config local/smoke/berth.yml` in one terminal, then in another:

```zsh
U="Authorization: Bearer smoke-inference-key" A="Authorization: Bearer smoke-admin-key" B=http://127.0.0.1:18080
curl -s $B/v1/models -H "$U"
curl -N $B/v1/chat/completions -H "$U" -H 'Content-Type: application/json' -d @local/smoke/chat.json
curl -s $B/api/v1/state -H "$A"
curl -s $B/api/v1/state -H "$U"
curl -s $B/v1/embeddings -H "$U" -H 'Content-Type: application/json' -d @local/smoke/chat.json
curl -s -X POST $B/api/v1/loads/<id>/unload -H "$A"
```

After the stop, nothing is left: `pgrep -fl "llama-server.*--alias smoke-model"` prints nothing. Of one that is left, `pgrep -fl` shows only the process's name on Linux; `pgrep -af` shows its command there.

The tests with a real `llama-server`:

```zsh
BERTH_TEST_LLAMA_SERVER=$program BERTH_TEST_CHAT_MODEL=$model BERTH_TEST_EMBEDDING_MODEL=/path/to/embedding-model.gguf uv run pytest tests/test_real_llama_server.py
```

## With pytest

The same, and more, without typing. The embedding model may be left out.

```powershell
$env:BERTH_TEST_LLAMA_SERVER = $program; $env:BERTH_TEST_CHAT_MODEL = $model; $env:BERTH_TEST_EMBEDDING_MODEL = "C:\path\to\embedding-model.gguf"
```

```powershell
uv run pytest tests/test_real_llama_server.py
```

What was seen, and with which versions, is in [design.md](design.md), "What `llama-server` does".

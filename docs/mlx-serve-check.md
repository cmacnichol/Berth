# `mlx-serve` check

A check by hand that Berth works with a real `mlx-serve`, alone and beside `llama-server` and oMLX ([issue 61](https://github.com/cmacnichol/Berth/issues/61)). Making images is a page of its own: [mlx-serve-images-check.md](mlx-serve-images-check.md).

**Run on 2026-12-25** on macOS 27.2.1, with `mlx-serve` 26.12.6, Homebrew's `llama-server` 1.2.0 (build 13368) and oMLX 0.8.9, and models that were already on the Mac. All steps passed but one. What was seen is in [design.md](design.md), "What `mlx-serve` does", and the sizes are in "Measured memory" there.

- **Failed: 3.3.** Berth did not notice that the context for embeddings was cut ([issue 117](https://github.com/cmacnichol/Berth/issues/117)). That is corrected since, and the step has not been run again.
- **Changed**: no DFlash draft on the Mac fits one of its models, so `TARGET` and `DRAFT` were a Gemma model and its assistant, and 4.2 expected `assistant`. In section 5 `gguf` had a stated size.
- **Not run**: 4.8, for want of a draft for the mixture-of-experts model.

The owner had approved it on the same day, with a second oMLX of its own and with models that are already on the host. For another run the owner is asked again, and before anything is downloaded or a model of an installed engine is unloaded.

What the steps expect comes from three places, and each step says which:

- *(read)*: from the documentation or source of `mlx-serve` 26.12.6. Nobody had seen it before the run above.
- *(seen)*: seen with a real `mlx-serve` 26.12.6 on a Mac, but without Berth ([design.md](design.md), "What `mlx-serve` does").
- No mark: what Berth does.

Anything else than what is expected is a finding: write it down, and go on with the next step.

| Criterion of issue 61 | Steps |
|---|---|
| Cold load, streamed answer, second request, idle unload, unload by hand, restart after a crash | 2.1 to 2.7, 2.16, 2.17 |
| A dropped request that was not streamed, a context above the model's own, a load that fails | 2.9 to 2.15 |
| Embeddings | 3.1 to 3.5 |
| A model with a draft, a draft that does not fit, drafting on and off | 4.1 to 4.8 |
| Nothing private in the log, nothing in `~/.mlx-serve` | 8.1 to 8.3 |
| Three engines loaded together inside the budget, answering at the same time | 5.1, 5.2 |
| An idle model on another engine makes room, a busy one is not cut off | 5.3 to 5.5 |
| Memory against what Berth counts, and an overhead for `mlx-serve` | 6.1 to 6.9 |
| The same with oMLX sharing the budget | 7.1 to 7.6 |
| Record | "Results" |

## Ask the owner first

On an inference host that is in use, each of these needs the owner's yes before the check starts:

- **The check itself, and when.** It takes memory and graphics time from what the host serves.
- **The `mlx-serve` program**: which version, and where it is put. Give it a folder of its own, not the place of an installed one.
- **The models**, and any that has to be downloaded.
- **A second oMLX** for sections 5 to 7. It runs beside the installed one, on another port and with its own data folder. Berth unloads every model it did not load itself, so it must never be pointed at an oMLX that others still use.
- **Unloading models of the installed engines**, if there is too little free memory without that.

Nothing on this page changes a service, the firewall, an installed engine or the LLM gateway. Everything listens on `127.0.0.1` and writes to `local/mlx-serve-check`. The one exception is the test oMLX, which also writes `~/.omlx/bin` in the account's home ([design.md](design.md), "What oMLX does").

What it needs:

| Name below | What |
|---|---|
| `CHAT` | A small MLX chat model whose own context length is at least 32768. `mlx-serve` and the test oMLX both load it, so its folder has to be directly inside `M` |
| `GGUF` | A GGUF chat model of about the same size, with the same context length |
| `EMBED` | An MLX embedding model |
| `TARGET`, `DRAFT` | An MLX chat model and a DFlash draft made for it |
| `WRONG` | A draft made for another model |
| `GEMMA`, `ASSISTANT` | Optional: a Gemma model and its assistant, for 4.6 and 4.7 |
| `EXPERTS`, `EXPERTS_DRAFT` | Optional: a mixture-of-experts model and a draft for it, for 4.8 |

For section 6, a second, larger `CHAT` is worth the time: with one size alone nobody can tell a factor from a fixed amount.

## 1. Set up

The commands are for zsh on macOS, in the repository's folder. `local/` is ignored by Git. Set these to your own paths. A model that you do not have can stay as it is; leave out its steps. The first line keeps zsh from changing a `!` in what is pasted.

```zsh
unsetopt bang_hist
MLX_SERVE=/path/to/mlx-serve LLAMA=/path/to/llama-server
export M=/path/to/mlx-models G=/path/to/gguf-models
CHAT="$M/chat-model" EMBED="$M/embedding-model" GGUF="$G/chat-model.gguf"
TARGET="$M/model-with-a-draft" DRAFT="$M/its-draft" WRONG="$M/draft-for-another-model"
GEMMA="$M/gemma" ASSISTANT="$M/its-assistant" EXPERTS="$M/mixture-of-experts" EXPERTS_DRAFT="$M/draft-for-experts"
W8A8=no-w8a8 IMAGE_GB=8
```

The last line is for the [image check](mlx-serve-images-check.md) only.

```zsh
umask 077; export T="$PWD/local/mlx-serve-check"; mkdir -p "$T/data" "$T/omlx" "$T/models/broken"; touch "$T/started" "$T/berth.log"
echo check-inference-key > "$T/inference.keys"; echo check-admin-key > "$T/admin.key"; openssl rand -hex 24 > "$T/omlx.key"
echo '{}' > "$T/models/broken/config.json"; : > "$T/models/broken/model.safetensors"
echo '{ "version": 1 }' > "$T/data/workloads.json"
```

`config` writes the host config. It takes the memory budget in GB, the hold limit in seconds, and for sections 5 to 7 a line for oMLX:

```zsh
config() { cat > "$T/berth.yml" <<YML
listen: 127.0.0.1:18080
keys: { inference_file: '$T/inference.keys', admin_file: '$T/admin.key' }
hold_s: ${2:-120}
drain_after_s: 10
memory: { budget_gb: $1 }
data_dir: '$T/data'
log_level: debug
models: { folders: ['$M', '$G', '$T/models'], default_engine: { gguf: llama-server, mlx: mlx-serve } }
engines:
  llama-server:
    type: llama-server
    program: '"$LLAMA"'
    options: { cache-ram: 1024 }
    ports: 19100-19109
    formats: [gguf]
    overhead_factor: 1.2
    settings: [task, context_length, parallel, idle_unload_s, keep_loaded, memory_gb, options]
    context_length: { default: 32768, max: 131072 }
  mlx-serve:
    type: mlx-serve
    program: '"$MLX_SERVE"'
    options: { log-level: warn, prefix-cache-mem: 2GB }
    ports: 19120-19129
    formats: [mlx]
    overhead_factor: 1.2
    overhead_gb: 4
    settings: [task, context_length, parallel, drafting, idle_unload_s, keep_loaded, memory_gb, options]
    context_length: { default: 32768, max: 4000000 }
  mlx-serve-images:
    type: mlx-serve
    tasks: [images]
    program: '"$MLX_SERVE"'
    options: { $W8A8: true, log-level: warn }
    ports: 19140-19149
    formats: [mlx]
    overhead_factor: 1.2
    overhead_gb: $IMAGE_GB
    settings: [task, idle_unload_s, keep_loaded, memory_gb, options]
YML
if [ -n "$3" ]; then cat >> "$T/berth.yml" <<YML
  omlx:
    type: omlx
    endpoint: http://127.0.0.1:18001
    admin_key_file: '$T/omlx.key'
    formats: [mlx]
    $3
    overhead_factor: 1.15
    overhead_gb: 1.2
    settings: [task, parallel, idle_unload_s, keep_loaded, memory_gb]
YML
fi; uv run berth check --config "$T/berth.yml"; }
```

The helper below talks only to the test Berth and to its engine instances. It needs `psutil`, which comes with Berth.

```zsh
cat > "$T/check.py" <<'PY'
"""Helper of docs/mlx-serve-check.md: check.py <function> <arguments>."""
import json, os, re, sys, threading, time, urllib.error, urllib.request
from pathlib import Path

import psutil

HERE = Path(__file__).parent
USER, ADMIN = ((HERE / name).read_text().strip() for name in ("inference.keys", "admin.key"))


def call(method, path, body=None, base="http://127.0.0.1:18080", key=ADMIN):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(base + path, data, method=method)
    request.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(request) as answer:
            return answer.status, json.load(answer)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def gb(size):
    return "?" if size is None else f"{size / 1e9:.2f}"


def state():
    return call("GET", "/api/v1/state")[1]


def lines(now):
    for one in now["loads"]:
        more = ("draft", "draining", "waits_for", "context_cut_to")
        more = ", ".join(f"{name}: {one[name]}" for name in more if one[name])
        yield (f"{', '.join(one['names'])} on {one['engine']}: {one['phase']}, {one['in_flight']}"
               f" in flight, {one['queued']} queued, reserved {gb(one['size_bytes'])} {more}")


def follow(seconds):
    """What is loaded, each time that something of it changes."""
    until, before = time.time() + float(seconds), None
    while time.time() < until:
        found = list(lines(state()))
        if found != before:
            print(time.strftime("%T"), *(found or ["nothing loaded"]), sep="\n  ", flush=True)
        before = found
        time.sleep(0.2)


def loads():
    """What is loaded, what was refused, and memory in GB."""
    now = state()
    for line, one in zip(lines(now), now["loads"]):
        print(line, "measured", gb(one["measured"] and one["measured"]["bytes"]))
    for kind in ("failed", "rejected"):
        for name, why in now[kind].items():
            print(f"{name} {kind}: {why}")
    for one in now["memory"]:
        print(f"{'pool of ' + one['engine'] if one['engine'] else 'budget'}:",
              f"reserved {gb(one['used_bytes'])} of {gb(one['capacity_bytes'])},",
              f"measured {gb(one['measured_bytes'])}")
    for one in now["memory_maxima"]:
        print(f"maximum of {one['engine']}: reserved {gb(one['used_bytes'])} of",
              f"{gb(one['max_bytes'])}, measured {gb(one['measured_bytes'])},",
              f"counts in full: {one['counts_in_full']}")
    for one in now["engines"]:
        print(one)
    print("free on the host:", gb(now["host_memory"]["available_bytes"]))


def engine_keys():
    """The key of each engine instance, by its port. Only its own account can read them."""
    found = {}
    for one in psutil.process_iter():
        try:
            command, given = one.cmdline(), one.environ()
        except psutil.Error:
            continue
        if "--port" in command and "BERTH_ENGINE_KEY" in given:
            found[int(command[command.index("--port") + 1])] = given["BERTH_ENGINE_KEY"]
    return found


def about():
    """What each mlx-serve of this check says of its model. The rest of its answers is not shown."""
    for port, key in sorted(engine_keys().items()):
        base = f"http://127.0.0.1:{port}"
        try:
            props = call("GET", "/props", base=base, key=key)[1]
            listed = call("GET", "/v1/models", base=base, key=key)[1]["data"]
        except OSError:
            continue
        said = props.get("settings", {})
        meta = next((one.get("meta", {}) for one in listed if one.get("loaded")), {})
        print(port, {"n_ctx": props.get("default_generation_settings", {}).get("n_ctx"),
                     "drafter": said.get("drafter"), "mtp": said.get("mtp")},
              {name: meta.get(name) for name in ("is_moe", "embedding_max_length", "context_length")})


def save(kind, name, entry):
    version = call("GET", "/api/v1/entries")[1]["version"]
    status, said = call("PUT", f"/api/v1/{kind}/{name}?version={version}&confirm=true", entry)
    if status != 200:
        return print(status, said["error"]["message"])
    served = said[kind][name]["served"]
    print(f"saved {name}: {served['engine']}, {gb(served['size_bytes'])} GB reserved")


def model(alias, path, *drafts):
    entry = {"format": "gguf" if path.endswith(".gguf") else "mlx", "files": {"model": path}}
    save("models", alias, entry | {"drafts": dict(one.split("=", 1) for one in drafts)})


def workload(name, alias, *settings):
    """Settings of an engine profile, such as parallel=2, and engine=<name>."""
    profile = {}
    for one in settings:
        key, value = one.split("=", 1)
        try:
            profile[key] = json.loads(value)
        except ValueError:
            profile[key] = value
    save("workloads", name, {"alias": alias, "engine": profile.pop("engine", None), "profile": profile})


def unload(name):
    """The loads this name uses, or all. Ends when they are gone."""
    for one in state()["loads"]:
        if name in ("all", *one["names"]):
            status, said = call("POST", f"/api/v1/loads/{one['id']}/unload")
            print(one["alias"], status, {key: said.get(key) for key in ("phase", "draining", "error")})
    while any(name in ("all", *one["names"]) for one in state()["loads"]):
        time.sleep(0.2)


def send(name, path, body, leave_after):
    """Sends a request and says how it went, without the answer. With `leave_after`, the client
    is gone after that many seconds."""
    began = time.time()

    def passed():
        return f"{time.time() - began:.1f} s"

    def leave():
        print(f"{name}: left after {passed()}", flush=True)
        os._exit(0)

    if leave_after:
        threading.Timer(float(leave_after), leave).start()
    request = urllib.request.Request("http://127.0.0.1:18080" + path, json.dumps(body).encode())
    request.add_header("Authorization", f"Bearer {USER}")
    try:
        answer = urllib.request.urlopen(request)
    except urllib.error.HTTPError as error:
        return print(f"{name}: {error.code} after {passed()}: {error.read().decode()}")
    if not body.get("stream"):
        said = json.load(answer)
        vectors = said.get("data")
        more = f"{len(vectors)} vectors of {len(vectors[0]['embedding'])} numbers" if vectors else ""
        return print(f"{name}: {answer.status} after {passed()}", more, said.get("usage") or "")
    events, text_after, ended = 0, None, "WITHOUT [DONE]"
    for line in answer:
        events += line.startswith(b"data: {")
        if text_after is None and re.search(rb'"(content|reasoning\w*)": ?"[^"]', line):
            text_after = passed()
        if b'"error"' in line:
            print(line.decode())
        if line.startswith(b"data: [DONE]"):
            ended = "[DONE]"
    print(f"{name}: {answer.status}, {events} events and {ended} after {passed()},",
          f"the first text after {text_after}")


def chat(name, text, stream, max_tokens, leave_after):
    body = {"model": name, "stream": stream, "max_tokens": int(max_tokens),
            "messages": [{"role": "user", "content": text}]}
    send(name, "/v1/chat/completions", body, leave_after)


def ask(name, stream="true", max_tokens=200, leave_after=None):
    chat(name, "List every whole number from 1 to 3000, separated by commas. Do not stop early and do not skip any.", stream == "true", max_tokens, leave_after)


def long(name, items, leave_after=None):
    """A long prompt, a new one each time, so that no cache has it."""
    costs = " ".join(f"Item {i} costs {i * 7919 % 1000}." for i in range(int(items)))
    chat(name, f"{time.time()} {costs} Which item costs most?", True, 50, leave_after)


def embed(name, count, words, leave_after=None):
    text = " ".join(["word"] * int(words))
    send(name, "/v1/embeddings", {"model": name, "input": [text] * int(count)}, leave_after)


def watch():
    """The most memory of each load and part of the budget, until the file `watching` is gone."""
    most, free = {}, []
    while (HERE / "watching").exists():
        now = state()
        sizes = [(f"{', '.join(one['names'])} on {one['engine']}, {one['phase']}",
                  one["size_bytes"], one["measured"]["bytes"])
                 for one in now["loads"] if one["measured"]]
        sizes += [(f"all of {one['engine'] or 'the budget'}", one["used_bytes"], one["measured_bytes"])
                  for one in now["memory"] + now["memory_maxima"] if one["measured_bytes"] is not None]
        for name, reserved, size in sizes:
            old = most.get(name, (0, 0, 0))
            most[name] = max(old[0], reserved), max(old[1], size), size
        free.append(now["host_memory"]["available_bytes"])
        time.sleep(0.2)
    for name, sizes in most.items():
        print("{}: reserved {}, most {}, last {}".format(name, *map(gb, sizes)))
    print(f"free on the host: first {gb(free[0])}, least {gb(min(free))}, last {gb(free[-1])}")


def log():
    """The lines of Berth's log with a key, a folder, or a text of these checks."""
    private = [file.read_text().strip() for file in (*HERE.glob("*.key"), HERE / "inference.keys")]
    private += [os.environ[name] for name in ("T", "M", "G", "HOME") if os.environ.get(name)]
    private += ["Count from", "thirty", "Which item", "costs", "word word"]
    private += ["red ball", "ball blue", "iVBORw0KGgo"]
    path = re.compile(r"(?<![\w/.:-])/(?!v1/|api/)[\w.~-]+/")
    lines = (HERE / "berth.log").read_text().splitlines()
    for number, line in enumerate(lines, 1):
        if path.search(line) or any(text in line for text in private):
            print(f"FOUND in line {number}: {line}")
    print(len(lines), "lines looked through")


globals()[sys.argv[1]](*sys.argv[2:])
PY
```

The rest are short names for the terminal:

```zsh
check() { uv run python "$T/check.py" "$@"; }
ask() { check ask "$@"; }
long() { check long "$@"; }
instances() { pgrep -fl "port 191[0-9][0-9] "; }
follow() { check follow "$@"; }
peaks() { touch "$T/watching"; check watch & sleep 2; ( "$@" ); rm "$T/watching"; wait; }
raw() { curl -sN http://127.0.0.1:18080/v1/chat/completions -H "Authorization: Bearer check-inference-key" -d "{\"model\":\"$1\",\"stream\":true,\"max_tokens\":200,\"messages\":[{\"role\":\"user\",\"content\":\"List every whole number from 1 to 3000, separated by commas. Do not stop early and do not skip any.\"}]}"; }
```

| Name | What it does |
|---|---|
| `raw <name>` | A chat request with `curl`, and the answer as it comes |
| `ask <name> [stream] [max_tokens] [seconds]` | A chat request. Prints one line about the answer, not the answer. With `seconds`, the client leaves after them |
| `long <name> <items> [seconds]` | The same with a long prompt, up to 12 tokens for each item |
| `check loads` | What is loaded, and the memory in GB |
| `follow <seconds>` | What is loaded, with the time, whenever it changes |
| `check about` | What the `mlx-serve` instances say of themselves |
| `check unload <name>` | Unloads by hand; `all` for all |
| `peaks <command>` | Runs a command, and then prints the most memory during it, by what Berth measures in that time |
| `instances` | The engine processes of this check. **It shows paths: do not copy its output into the results** |

Look whether the ports are free, and write the config with a budget well below what the host has free now, such as 40:

```zsh
lsof -nP -iTCP -sTCP:LISTEN | grep -E ':(18080|18001|191[0-4][0-9]) '
config 40
```

Expected: nothing from the first line, then `0 names can be served` and no `error:`. An `error:` about a program or folder that is not there is fine for an engine you do not use: Berth starts without it.

**Start Berth in a second terminal**, in the same folder. `tee` keeps the log for section 8, and `-i` lets it live through a Ctrl-C:

```zsh
uv run berth serve --config local/mlx-serve-check/berth.yml 2>&1 | tee -ai local/mlx-serve-check/berth.log
```

Expected: `listening on 127.0.0.1 port 18080`, and `instances` prints nothing. Then, in the first terminal:

```zsh
check model mlx-chat "$CHAT"; check workload chat mlx-chat parallel=2
check workload brief mlx-chat context_length=4096 idle_unload_s=15
check workload tiny mlx-chat context_length=512
check workload wide mlx-chat context_length=2000000
check model broken "$T/models/broken"
```

Expected: `saved` for each line. A load counts as its files times 1.2, plus 4 GB.

Keep a copy of "Results", at the end of this page, in `local/` and fill it in while you go. Start with the versions:

```zsh
date +%F; sw_vers -productVersion; sysctl -n machdep.cpu.brand_string hw.memsize; git rev-parse --short HEAD; "$MLX_SERVE" --version; "$LLAMA" --version; omlx --version
```


## 2. Chat

| Step | Type | Expected | Write down |
|---|---|---|---|
| 2.1 Cold load | `raw chat` | A pause, then `data:` lines with text, one by one, up to `data: [DONE]`. `model` in them is `chat`. Berth's log has `mlx-chat on mlx-serve is loading` and `is ready after … s` | The seconds until ready |
| 2.2 Loaded model | `ask chat; instances` | No pause and no new line `is loading`. One process, with `--no-drafter --no-plugins --metrics` at the end | Time to the first text |
| 2.3 Load again | `check unload chat; ask chat` | Ready sooner than in 2.1 when that was the first load by this version, which compiles its kernels *(read)* | Time until ready |
| 2.4 Queue | `ask chat true 1500 & ask chat true 1500 & ask chat true 1500 & sleep 3; check loads; wait` | 2 in flight and 1 queued. Three answers with `[DONE]`, the last after the others | As seen |
| 2.5 Idle unload | `ask brief; sleep 20; check loads; instances` | `brief` is gone, and its process too. The log says `is being unloaded: idle for 15 s` and `is unloaded after … s`, which was 1.3 s to 2.5 s without Berth *(seen)* | How long the unload took |
| 2.6 Unload by hand | `ask chat; check unload chat; check loads; instances` | `202`, then no load and no process. The log says `unload asked for by hand` | How long it took |
| 2.7 Unload a busy one | `ask chat true 1500 & sleep 5; check unload chat; wait` | `202` with `'draining': 'unload'`. The answer is complete, `[DONE]`, and only then the load goes | As seen |
| 2.8 Client leaves, streamed | `ask chat; ask chat true 3000 3; follow 5` | 0 in flight after 1 s to 2 s: the engine stops at once, and its count of requests is made about every 2 s *(seen)* | As seen |
| 2.9 Client leaves, not streamed | `ask chat false 3000 3; follow 5` | The same *(seen)* | How long it stayed 1 in flight |
| 2.10 Client leaves while the prompt is read | `long chat 2000` first: raise 2000 until text takes over 5 s, and give `chat` a larger `context_length` if it needs one. Then `long chat 2000 2; follow 10` | 1 in flight until the engine has noticed, about 5 s after the request had come *(seen)*, then 0 | Both times |
| 2.11 The next request | `long chat 2000 2; ask chat` | An answer, with no new load | Time to the first text |
| 2.12 Context above the model's own | `ask wide; check loads; check about` | An answer. `context_cut_to` is the model's own length, and so is `n_ctx` of that instance *(seen)*. The log warns once: `gets a context of … tokens per request, not the 2000000 of its profile` | The length, and the measured memory beside that of `chat` |
| 2.13 Prompt above the context | `ask tiny; long tiny 500` | An answer, then `400` with the engine's reason *(seen)*. The log has `the engine answered so; what it said is not logged` | The engine's words |
| 2.14 A load that fails | `ask broken; ask broken; check loads; instances` | `502` with `code` `load_failed` and a reason without a path, both times. `broken failed` in `check loads`, and no process for it. What `mlx-serve` does with such a folder is not known: if it starts, or never gets ready within 300 s, write that down | The reason, and the last output of the engine in the log |
| 2.15 Engine options | `check workload odd mlx-chat 'options={"no-such-option":1}'`, then `check workload odd mlx-chat 'options={"prefix-cache-mem":"1GB"}'; ask odd; instances` | The edit is refused: not an option that Berth offers. Then an answer, from an instance with `--prefix-cache-mem 1GB` once: the model's option replaces the engine's | As seen |
| 2.16 Crash of Berth | `ask chat; pkill -9 -f "berth serve --config local/mlx-serve-check/berth.yml"; instances`. Start Berth again in its terminal, then `instances; ask chat` | The engine outlives Berth. After the start the log has `stopping … engine instances an earlier Berth left`, and `instances` shows nothing until `ask` loads the model anew | How many were left, and that none is after the start |
| 2.17 Stop | `ask chat true 1500`, and Ctrl-C in Berth's terminal while it streams. Then `instances` | The answer ends with `[DONE]`, Berth logs `stopped`, and no process is left | As seen |

Start Berth again for the next section. If an answer ends too early for a step, raise its `max_tokens`.

## 3. Embeddings

```zsh
check model mlx-embed "$EMBED"; check workload find mlx-embed task=embeddings context_length=512
check workload find-short mlx-embed task=embeddings context_length=64
check workload find-wide mlx-embed task=embeddings context_length=2000000
```

`check embed <name> <inputs> <words> [seconds]` sends that many inputs of that many words each. With `seconds`, the client leaves after them.

| Step | Type | Expected | Write down |
|---|---|---|---|
| 3.1 Vectors | `check embed find 3 20; check embed find 3 20; instances` | Status 200 and 3 vectors, both times, the second without a load. The process has `--embedding-max-length 512` | How many numbers a vector has |
| 3.2 The longest input | `check embed find-short 3 20; check embed find-short 3 200` | 3 vectors, then `400` that names the place of the input in the list *(read)*. Nothing is cut off without a word | The engine's words |
| 3.3 Above the model's own | `check embed find-wide 1 20; check loads; check about` | `context_cut_to` is the model's own length, and one warning in the log. It is `embedding_max_length`, or `context_length` where the engine says `null` for that | The length, and which of the two said it |
| 3.4 Client leaves | `check embed find 2000 300`: change 2000 until it takes 20 s to 30 s, and note the time. Then `check embed find 2000 300 2; follow 35` | The engine computes to the end for nobody *(seen)*. 1 in flight until about the time noted, and only then 0. An answer to a request comes only when the engine is done with it *(read)* | Both times |
| 3.5 Unload and stop meanwhile | `check embed find 2000 300 2; check unload find`. Then `check embed find 2000 300 2`, and at once Ctrl-C in Berth's terminal. Then `instances` | The unload waits until the engine is done. The stop does not: the log says that the engine `did not stop and is killed` after 10 s, because it finishes its work first *(seen)*. Then `stopped`, and no process is left | How long the stop took |

Start Berth again.

## 4. Drafts

```zsh
check model mlx-target "$TARGET" draft="$DRAFT" wrong="$WRONG"
check workload plain mlx-target; check workload fast mlx-target drafting=true draft=draft
check workload bad mlx-target drafting=true draft=wrong
```

`drafting` stands for a draft model only. MTP and PLD of the engine are on in both `plain` and `fast`, as in real use ([configuration.md](configuration.md), "The `mlx-serve` support profile").

| Step | Type | Expected | Write down |
|---|---|---|---|
| 4.1 Drafting off | `check unload all; ask plain; check loads; check about` | An answer. No `draft` in the load, and `drafter` is `none` *(read)* | As seen |
| 4.2 Drafting on | `ask fast; check loads; check about` | An answer. The load has `draft`, and `drafter` is `dflash` *(read)*. `plain` and `fast` are two loads: both stay loaded if they fit in the budget, else `plain` was unloaded for `fast` | As seen, and `is_moe` |
| 4.3 On and off | `ask plain; ask fast; ask plain; ask fast` | Four answers, each from the load with the right draft | As seen |
| 4.4 Speed and memory | `peaks ask plain false 4000`, then `peaks ask fast false 4000` | Two whole answers | Seconds and tokens (`usage`, if there is one) of both, and the most memory of both. The difference beyond the files of the draft is what it takes in a long answer |
| 4.5 A draft that does not fit | `ask bad; ask bad; check loads; instances` | `502` with a reason and without a path, both times, and never an answer. The engine ends with exit code 1 *(seen)*. No process is left for it | The reason, and the engine's last output in the log |
| 4.6 A Gemma assistant, optional | `check model gemma "$GEMMA" helper="$ASSISTANT"; check workload assisted gemma drafting=true; ask assisted; check about` | Either an answer, with `drafter` `assistant` and `default_on` of `mtp` false, or `502`: `the engine drafts with the model's own MTP, not with the draft` *(read)* | Which |
| 4.7 The same without MTP, optional | `check workload assisted gemma drafting=true 'options={"no-mtp":true}'; ask assisted; check about` | An answer, and `drafter` is `assistant` *(read)* | As seen |
| 4.8 Mixture of experts, optional | `check model experts "$EXPERTS" helper="$EXPERTS_DRAFT"; check workload expert experts drafting=true; ask expert; check about` | With a DFlash draft an answer, and `is_moe` true. With a Gemma assistant `502`: `the engine does not use this kind of draft with a mixture-of-experts model` *(read)* | Which draft, and as seen |

For some models `mlx-serve` skips a draft with a warning and serves the model without it *(read)*. Berth then answers `502` with `the engine cannot use the draft with this model`. If that happens in any step, write down the model and the draft.

## 5. Several engines at once

`mlx-chat` runs on `mlx-serve` and on the test oMLX here. Berth sees two loads.

**Sizes.** Stop Berth, type this, and start Berth again:

```zsh
config 200 120 "memory_pool_gb: 100"
```

Nothing is loaded with these two numbers: they only let the next lines through, and each prints what it reserves.

```zsh
check model gguf-chat "$GGUF"; check workload gguf gguf-chat parallel=2
check workload on-omlx mlx-chat engine=omlx parallel=2
check workload chat mlx-chat parallel=2; check workload chat-2 mlx-chat parallel=2 context_length=16384
```

Call the sizes `g` (`gguf`), `c` (`chat`, the same for `chat-2`) and `o` (`on-omlx`), and `d` the difference between `g` and `c`. The three have to fit, and a fourth must not:

- `POOL` is `o` plus 1, rounded up.
- `BUDGET` is `POOL + g + c + d + 0.5`. `d + 0.5` has to be less than the smaller of `g` and `c`. The fixed part of `mlx-serve` alone can make `c` too large for that beside a small GGUF model: then give `gguf` a size close to `c`, with `memory_gb=5` for example at the end of its line above. The host needs this much memory free.

Stop Berth, and set both. `GUARD` is a number of GB clearly above the pool:

```zsh
BUDGET=30 POOL=10 GUARD=20
config "$BUDGET" 120 "memory_pool_gb: $POOL"
```

**Start the test oMLX in a third terminal**, in the same folder. Set `M` and `GUARD` there too. The key goes in through the environment, not the command line:

```zsh
OMLX_API_KEY="$(cat local/mlx-serve-check/omlx.key)" omlx serve --host 127.0.0.1 --port 18001 --base-path "$PWD/local/mlx-serve-check/omlx" --model-dir "$M" --memory-guard-gb "$GUARD"
```

Then start Berth, and define this in the first terminal:

```zsh
three() { ask gguf true "$1" & ask chat true "$1" & ask on-omlx true "$1" & sleep 3; check loads; wait; }
```

| Step | Type | Expected | Write down |
|---|---|---|---|
| 5.1 Set up well | `check loads` | For `omlx`: `answers` true, `waits_for` none, no `problems`, no `others` | Any problem |
| 5.2 Three at once | `ask gguf; ask chat; ask on-omlx; three 1500` | All three are loaded, with 1 in flight each at the same moment. What is reserved is within the budget and the pool. Three answers with `[DONE]` | The three times, and the measured memory |
| 5.3 An idle one makes room | `ask gguf; ask chat; ask on-omlx; ask chat-2; check loads` | `gguf` was used longest ago, and is unloaded: the log says `its room is needed for mlx-chat`. `chat`, `chat-2` and `on-omlx` stay. A model of `llama-server` made room for one of `mlx-serve` | What was unloaded |
| 5.4 The other way round | `ask gguf; check loads` | `chat` on `mlx-serve` is unloaded for it, and `gguf` answers | What was unloaded |
| 5.5 A busy one is not cut off | `check unload chat-2; ask gguf; ask chat`, then `ask gguf true 4000 & ask chat true 4000 & sleep 2; ask chat-2 & follow 30; wait` | `chat-2` waits for room. At once one of the busy ones has `draining: room`. Whichever of the two is idle first is unloaded, and not before. Then `chat-2` loads. Three answers with `[DONE]` | Which one was drained, which one went, and how long `chat-2` waited |

If an answer in 5.5 ends before `chat-2` is asked, nothing is drained: raise 4000 and do it again.

## 6. Memory

This compares what the engines take with what Berth counts. `peaks` prints for each load what is reserved, the most that was measured in each phase, and the last; then the free memory of the host. It asks Berth five times a second, so it can miss a short peak. Berth itself asks an oMLX only every 2 s. For an oMLX the number of the model itself is from its load, so look at `all of omlx` there.

```zsh
two() { long "$1" "$2" & long "$1" "$2" & wait; }
together() { long gguf "$1" & long chat "$1" & long on-omlx "$1" & wait; }
```

| Step | Type | Expected | Write down |
|---|---|---|---|
| 6.1 Nothing loaded | `check unload all; peaks sleep 10` | `all of the budget` is 0. oMLX's process takes something without a model too | Free memory, and `all of omlx` |
| 6.2 Loading | `check unload all; peaks ask chat` | The most while loading is not above what is reserved | The most while `loading` and while `loaded` |
| 6.3 A long prompt | `peaks long chat 2000` | Not above what is reserved. More than in 6.2: a small model took 3.1 GB when ready and 7.3 GB at its peak, with prompts of up to 53,000 tokens *(seen)* | The most, and the length of the prompt |
| 6.4 Two at once | `peaks two chat 2000` | The same | The most |
| 6.5 A second look | `footprint "$(pgrep -f "port 1912[0-9] ")"` | The peak of the footprint, if it shows one, is not far above the most so far. Then `peaks` has missed nothing. What it prints was not looked at for this page | That number |
| 6.6 Unloaded | `check unload chat; peaks sleep 10` | The host's free memory is about what it was in 6.1 | Free memory. For `gguf`, whose file is mapped, it can stay too low by the size of the file ([design.md](design.md), "Free memory"): then look again after some minutes, and note when it is back |
| 6.7 The others alone | `check unload all; peaks ask gguf; peaks long gguf 2000; peaks two gguf 2000; check unload gguf; peaks sleep 10`. The same with `on-omlx` in place of `gguf`. For embeddings `check unload all; peaks check embed find 200 300; peaks check embed find 200 300`. For a draft the numbers of 4.4 | The same | The same for each |
| 6.8 All together | `ask gguf; ask chat; ask on-omlx; peaks three 1500; peaks together 2000` | Each takes about what it took alone. `all of the budget` and `all of omlx` are not above their capacity, and the host has memory free | The most of each, and the least free memory |
| 6.9 A larger model | `check unload all; check model mlx-chat "$M/larger-chat-model"`, with the folder of yours, and 6.2 to 6.6 again. If the budget has no room for it, stop Berth and use a larger one. Then `check model mlx-chat "$CHAT"` | The same | The same |

**The overhead of `mlx-serve`.** For each row of `mlx-serve`, the files are `(reserved - 4) / 1.2`, and what it took above them is the most minus the files.

- When that is about the same for the small and the large model, it is a fixed amount: it belongs in `overhead_gb`, and the factor can be close to 1.
- When it grows with the files, it belongs in `overhead_factor`.
- For the factor chosen, `overhead_gb` is the largest `most - files × factor` of all rows, rounded up. Embeddings can need less than chat: note both.

It holds only for the context length, the prompts and the `--prefix-cache-mem` used here, because no estimate goes by the context. Write them beside it.

## 7. With a shared budget

The same with an oMLX that shares the budget (`memory_max_gb`, [issue 60](https://github.com/cmacnichol/Berth/issues/60)) in place of a pool. It has run with a fake oMLX only.

Stop Berth and the test oMLX. `BUDGET` is now `g + c + o` plus the difference between the largest and the smallest of them, plus 0.5. That sum of difference and 0.5 has to be less than the smallest of the three. `GUARD` has to be clearly above `BUDGET`. Set both, `GUARD` in the third terminal too, start the test oMLX as in section 5, then:

```zsh
config "$BUDGET" 120 "memory_max_gb: $BUDGET"
```

Expected: a line that says who shares the budget, with `omlx (at most …)`. Start Berth.

| Step | Type | Expected | Write down |
|---|---|---|---|
| 7.1 Set up well | `check loads` | One budget and no pool. `maximum of omlx`, with `counts in full: False`, and no `problems` | Any problem |
| 7.2 Three at once | `ask gguf; ask chat; ask on-omlx; three 1500` | As 5.2, with all three in the one budget | The three times, and the measured memory |
| 7.3 oMLX makes room | `ask on-omlx; ask gguf; ask chat; ask chat-2; check loads` | The model in oMLX was used longest ago, and is unloaded for `chat-2` | What was unloaded, and what oMLX's process still takes: `measured` of `maximum of omlx`. No size counts that |
| 7.4 And gets room | `ask on-omlx; check loads` | `gguf` is unloaded for it. oMLX loads the model although other engines have most of the memory, because its guard is a fixed number *(read, in oMLX's source)* | What was unloaded |
| 7.5 Busy ones are not cut off | `check unload chat-2; ask gguf; ask chat; ask on-omlx`, then `ask gguf true 4000 & ask chat true 4000 & ask on-omlx true 4000 & sleep 2; ask chat-2 & follow 30; wait` | As 5.5, with one more that is busy. Four answers with `[DONE]` | Which one was drained, and which one went |
| 7.6 Memory | `check unload chat-2; ask gguf; ask chat; ask on-omlx; peaks three 1500; peaks together 2000` | `all of the budget`, which has oMLX's whole process in it, is not above the budget | The most, and the least free memory |

## 8. The log and other files

Do this last, because it looks at all that the steps have left. The log is at `debug`, so it has the most that Berth ever writes.

| Step | Type | Expected | Write down |
|---|---|---|---|
| 8.1 Log | `check log` | No line with `FOUND`. It looks for the keys, the folders, any other absolute path, and words of the prompts and answers used here | Any line it finds, without the private part |
| 8.2 By eye | Look through `local/mlx-serve-check/berth.log`, above all at the lines after `last output before it failed` | `...` in place of each folder, and nothing that came from a request | As seen |
| 8.3 The account's own folder | `find ~/.mlx-serve -newer "$T/started"; find "$T/data/mlx-serve-home"` | Nothing from the first, or that there is no such folder. The second shows what the engine keeps in its own `HOME`: nothing was written there without Berth *(seen)* | What the second shows, by name |

When an installed `mlx-serve` of the same account runs meanwhile, it may write to `~/.mlx-serve` itself. Then 8.3 says nothing: note it as not run.

**Not covered here**: models and drafts of the catalog on `mlx-serve`, which need ModelHarbor's own agent, and rerank, which `mlx-serve` does not have.

## 9. Clean up

Stop Berth and the test oMLX with Ctrl-C. `instances` prints nothing. The check wrote only to `local/mlx-serve-check`, which can be deleted once the results are written down, and to `~/.omlx/bin`.

## Results

Fill in a copy in `local/`. **No hostnames, addresses, account names, paths, keys, prompts or answers**, because the results become public. Name a model by its public name, or by its kind, bits and size.

| | |
|---|---|
| Date | |
| Approved by the owner on, and for what | |
| macOS, chip and memory | |
| Berth, commit | |
| `mlx-serve`, version | |
| `llama-server`, version | |
| oMLX, version | |
| `CHAT`, and the larger one | |
| `GGUF` | |
| `EMBED` | |
| `TARGET`, `DRAFT` and `WRONG` | |
| `GEMMA`, `ASSISTANT`, `EXPERTS` and its draft | |
| What else the host ran meanwhile | |

For each step: passed, failed or **not run**, and what was to be written down. A step that was changed is not passed as it stands: say what was changed.

| Step | Result | What was seen |
|---|---|---|
| 2.1 Cold load | | |
| 2.2 Loaded model | | |
| 2.3 Load again | | |
| 2.4 Queue | | |
| 2.5 Idle unload | | |
| 2.6 Unload by hand | | |
| 2.7 Unload a busy one | | |
| 2.8 Client leaves, streamed | | |
| 2.9 Client leaves, not streamed | | |
| 2.10 Client leaves while the prompt is read | | |
| 2.11 The next request | | |
| 2.12 Context above the model's own | | |
| 2.13 Prompt above the context | | |
| 2.14 A load that fails | | |
| 2.15 Engine options | | |
| 2.16 Crash of Berth | | |
| 2.17 Stop | | |
| 3.1 Vectors | | |
| 3.2 The longest input | | |
| 3.3 Above the model's own | | |
| 3.4 Client leaves | | |
| 3.5 Unload and stop meanwhile | | |
| 4.1 Drafting off | | |
| 4.2 Drafting on | | |
| 4.3 On and off | | |
| 4.4 Speed and memory | | |
| 4.5 A draft that does not fit | | |
| 4.6 A Gemma assistant | | |
| 4.7 The same without MTP | | |
| 4.8 Mixture of experts | | |
| 5.1 Set up well | | |
| 5.2 Three at once | | |
| 5.3 An idle one makes room | | |
| 5.4 The other way round | | |
| 5.5 A busy one is not cut off | | |
| 7.1 Set up well, shared | | |
| 7.2 Three at once, shared | | |
| 7.3 oMLX makes room | | |
| 7.4 And gets room | | |
| 7.5 Busy ones are not cut off, shared | | |
| 7.6 Memory, shared | | |
| 8.1 Log | | |
| 8.2 By eye | | |
| 8.3 The account's own folder | | |

Memory, steps 6.1 to 6.9, in GB. `BUDGET`, `POOL` or maximum, and `GUARD`:

| Load | Files | Reserved | Most, loading | Most, short answer | Most, long prompt | Most, two at once | Host free before, least, after the unload |
|---|---|---|---|---|---|---|---|
| Nothing | | | | | | | |
| `chat` on `mlx-serve` | | | | | | | |
| The larger `chat` | | | | | | | |
| `find` on `mlx-serve` | | | | | | | |
| `plain` on `mlx-serve` | | | | | | | |
| `fast` on `mlx-serve` | | | | | | | |
| `gguf` on `llama-server` | | | | | | | |
| oMLX, its whole process | | | | | | | |
| All three | | | | | | | |

Tokens in the long prompts:

Overhead of `mlx-serve` that follows, `overhead_factor` and `overhead_gb`, for chat and for embeddings:

**Where the results go.** What was seen goes into [design.md](design.md), "What `mlx-serve` does", and the sizes into "Measured memory" there. [plan.md](plan.md) says what passed, what failed and what was not run, with the date and versions, and loses under "Unverified" what is settled. The overhead goes into [berth.first-start.example.yml](../config/berth.first-start.example.yml). The top of this page then says when it was run, and with what. Each finding becomes an issue.

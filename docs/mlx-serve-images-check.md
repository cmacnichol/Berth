# `mlx-serve` image check

Two checks by hand of image models on `mlx-serve`. **Neither has been run as written.** A shorter run through Berth on 2026-12-29 is in [design.md](design.md), "Images on `mlx-serve`". They wait until after the first release (owner, 2026-12-25).

- **Part 1, the trial**: `mlx-serve` alone, without Berth ([issue 69](https://github.com/cmacnichol/Berth/issues/69)). It comes first, because its results change what part 2 has to use and expect.
- **Part 2**: Berth with the same models ([issue 73](https://github.com/cmacnichol/Berth/issues/73)). It uses the set-up of [mlx-serve-check.md](mlx-serve-check.md), section 1. The rest of that page is not needed for it.

What a step expects of `mlx-serve` was read in the documentation and source of version 26.12.6, and nobody has seen any of it with an image model ([design.md](design.md), "Images on `mlx-serve`"). Such a line has *(read)*. What Berth does has run with a fake engine only. Anything else than what is expected is a finding: write it down, and go on with the next step.

| Criterion | Steps |
|---|---|
| 69: start | 2.1, 2.2 |
| 69: memory, time | 2.3 to 2.6 |
| 69: a second waiting request and the hold limit | 2.7 |
| 69: client leaves | 2.8, 2.9 |
| 69: running requests | 2.10 |
| 69: stop | 2.11, 2.12 |
| 69: answers | 2.13 to 2.16 |
| 69: adapters | 2.17 to 2.19 |
| 69: output | 2.20 |
| 69: results in the design, corrections | 3 |
| 73: cold load, second request, streamed, idle unload, unload by hand | 5.1 to 5.3, 5.7 to 5.9 |
| 73: editing in both ways | 5.4 to 5.6 |
| 73: two requests at once, the hold limit | 5.10 to 5.12 |
| 73: a client that leaves, and the next request | 5.13, 5.14 |
| 73: an image too large, a request that names an adapter file | 5.15 to 5.17 |
| 73: beside a chat model on another engine | 6.1 to 6.4 |
| 73: memory, and `overhead_gb` in the example | 7.1 to 7.3 |
| 73: nothing private in the log | 8.1, 8.2 |
| 73: record | "Results" |

## Ask the owner first

On an inference host that is in use, each of these needs the owner's yes before the check starts:

- **Each part, and when.** Making pictures takes the graphics processor for minutes, and everything else the host serves is slower meanwhile.
- **The `mlx-serve` program**: which version, and where it is put. Give it a folder of its own, not the place of an installed one.
- **The two models**, and the download if they are not there: FLUX.2 klein 4B and Qwen-Image-2.1 Turbo, both 4-bit and in MLX form.
- **Unloading models of the installed engines**, if there is too little free memory without that.
- **Steps 2.16 and 5.15 by themselves**: they ask for pictures that are meant to be too large, for the model or for the memory. The engine should make the first smaller and refuse the second before it starts *(read)*. If it does neither, the host can run out of memory. In the trial the helper kills the test engine when the host has less than `KEEP_FREE` GB free; behind Berth nothing does, so 5.15 is only for when `full` was refused in 2.16.

Nothing on this page changes a service, the firewall, an installed engine or the LLM gateway. Everything listens on `127.0.0.1`, and writes to `local/mlx-serve-images` and `local/mlx-serve-check`.

## Part 1: the trial without Berth

### 1. Set up

The commands are for zsh on macOS, in the repository's folder. `local/` is ignored by Git. `FLUX` and `QWEN` are the models' own folders. `BIG` is the largest size to ask for. The engine makes no picture larger than 2048x2048 with Qwen and 1536x1536 with FLUX.2 *(read)*, so with FLUX.2 a `BIG` of 2048x2048 gives 1536x1536. `KEEP_FREE` is the free memory in GB below which the helper kills the test engine.

```zsh
export MLX_SERVE=/path/to/mlx-serve KEEP_FREE=10
FLUX=/path/to/mlx-models/flux2-klein-4b-4bit QWEN=/path/to/mlx-models/qwen-image-turbo-4bit BIG=2048x2048
```

```zsh
umask 077; P="$PWD/local/mlx-serve-images"; mkdir -p "$P/home" "$P/out"; touch "$P/started"
images() { uv run python "$P/images.py" "$@"; }
image() { images image "$@"; }
cases() { image "$1-new" 1024x1024; image "$1-new-big" "$BIG"; image "$1-edit" 1024x1024 edit="$P/out/$1-new.png"; image "$1-edit-big" "$BIG" edit="$P/out/$1-new-big.png"; }
```

This helper starts the engine with the options that Berth would give it, asks for pictures, and measures. It takes the sizes of files and memory the way Berth does.

```zsh
cat > "$P/images.py" <<'PY'
"""Helper of docs/mlx-serve-images-check.md: images.py <function> <arguments>."""
import base64, json, os, secrets, subprocess, sys, threading, time, urllib.error, urllib.request
from collections import Counter
from pathlib import Path

import psutil

from berth.model_files import ModelFolders
from berth.processes import host_memory, memory_of

HERE = Path(__file__).parent
ENGINE, BERTH = "http://127.0.0.1:19200", "http://127.0.0.1:18080"


def gb(size):
    return f"{size / 1e9:.2f}"


def engine():
    return psutil.Process(int((HERE / "engine.pid").read_text()))


def start(folder, *options):
    """Starts mlx-serve as Berth does, with a HOME of its own, and waits until it is ready."""
    try:
        urllib.request.urlopen(ENGINE + "/health", timeout=5).close()
        return print("one still runs: images stop")
    except OSError:
        pass
    files = sum(ModelFolders([Path(folder)]).measure(Path(folder), "mlx").sizes.values())
    keep = ("PATH", "TMPDIR", "USER", "LOGNAME", "LANG")
    given = {name: os.environ[name] for name in keep if name in os.environ}
    command = [os.environ["MLX_SERVE"], "--host", "127.0.0.1", "--port", "19200", "--model", folder]
    command += [*options, "--log-file", "off", "--log-level", "warn"]
    command += ["--api-key-env", "BERTH_ENGINE_KEY", "--api-key-strict"]
    command += ["--no-drafter", "--no-plugins", "--metrics"]
    key = secrets.token_urlsafe(32)
    (HERE / "engine.key").write_text(key)
    given |= {"HOME": str(HERE / "home"), "BERTH_ENGINE_KEY": key}
    began = time.time()
    with (HERE / "engine.log").open("ab") as out:
        process = subprocess.Popen(command, env=given, stdout=out, stderr=out,
                                   start_new_session=True)
    (HERE / "engine.pid").write_text(str(process.pid))
    while process.poll() is None:
        try:
            urllib.request.urlopen(ENGINE + "/health", timeout=5).close()
            took = time.time() - began
            size = memory_of(process.pid)
            return print(f"ready after {took:.1f} s, files {gb(files)}, memory {gb(size)}")
        except OSError:
            time.sleep(0.1)
    print(f"ended with exit code {process.returncode}. Its output is in engine.log")


def stop():
    process, began = engine(), time.time()
    process.terminate()
    process.wait()
    print(f"stopped after {time.time() - began:.1f} s")


class Memory(threading.Thread):
    """The most memory of the engine during a request. Kills it when the host runs short."""

    def __init__(self):
        super().__init__(daemon=True)
        self.process, self.sizes, self.free, self.over = engine(), [], [], threading.Event()
        self.measure()
        self.start()

    def measure(self):
        self.sizes.append(memory_of(self.process.pid) or 0)
        self.free.append(host_memory()[1])

    def run(self):
        while not self.over.wait(0.1):
            self.measure()
            if self.free[-1] < float(os.environ.get("KEEP_FREE", 10)) * 1e9:
                print("KILLED the engine: the host has too little free memory", flush=True)
                return self.process.kill()

    def __str__(self):
        self.over.set()
        self.join()
        first, most, last = self.sizes[0], max(self.sizes), self.sizes[-1]
        return (f"memory before {gb(first)}, most {gb(most)}, after {gb(last)};"
                f" least free on the host {gb(min(self.free))}")


def shape(data):
    """What an answer looks like, without what is in it."""
    if isinstance(data, dict):
        return {name: shape(one) for name, one in data.items()}
    if isinstance(data, list):
        return [shape(one) for one in data]
    return f"<{len(data)} characters>" if isinstance(data, str) and len(data) > 300 else data


def keep(name, data):
    """Writes the pictures of an answer to files, and says how large they really are."""
    for number, one in enumerate(data.get("data") or []):
        picture = base64.b64decode(one.get("b64_json") or "")
        file = HERE / "out" / (f"{name}.png" if number == 0 else f"{name}-{number + 1}.png")
        file.write_bytes(picture)
        wide, high = (int.from_bytes(picture[at:at + 4]) for at in (16, 20))
        kind = f"PNG, {wide}x{high}" if picture.startswith(b"\x89PNG") else "NOT A PNG"
        print(f"  {file.name}: {kind}, {len(picture)} bytes")


def image(name, size, *settings):
    """Asks for one picture. Settings are fields of the request, name=value, and these:
    to=<workload> through Berth, edit=<file>[,<file>], leave=<seconds>."""
    body = {"model": "trial", "prompt": "A red ball on a white table.", "size": size}
    for one in settings:
        key, value = one.split("=", 1)
        try:
            body[key] = json.loads(value)
        except ValueError:
            body[key] = value
    to, leave = body.pop("to", None), body.pop("leave", None)
    if files := body.pop("edit", None):
        first, *more = (base64.b64encode(Path(one).read_bytes()).decode() for one in files.split(","))
        body |= {"mode": "edit", "image": first, "prompt": "Make the ball blue."}
        body |= {"ref_images": more} if more else {}
    request = urllib.request.Request((BERTH if to else ENGINE) + "/v1/images/generations",
                                     json.dumps(body | ({"model": to} if to else {})).encode())
    request.add_header("Content-Type", "application/json")
    key = HERE.parent / "mlx-serve-check" / "inference.keys" if to else HERE / "engine.key"
    request.add_header("Authorization", f"Bearer {key.read_text().strip()}")
    memory, began = "" if to else Memory(), time.time()

    def passed():
        return f"{time.time() - began:.1f} s"

    def left():
        print(f"{name}: left after {passed()}", flush=True)
        os._exit(0)

    if leave:
        threading.Timer(leave, left).start()
    try:
        answer = urllib.request.urlopen(request)
    except urllib.error.HTTPError as error:
        wait = error.headers["Retry-After"]
        print(f"{name}: {error.code} after {passed()}: {error.read().decode()}",
              f"Retry-After: {wait}." if wait else "",
              f"Berth-Alias: {error.headers['Berth-Alias']}" if to else "")
        return print(f"  {memory}") if memory else None
    except OSError as error:
        return print(f"{name}: no answer after {passed()}: {error}")
    with answer:
        if not body.get("stream"):
            said = json.load(answer)
            print(f"{name}: {answer.status} after {passed()}: {shape(said)}")
        else:
            said, seen = {}, Counter()
            for line in answer:
                if line.startswith(b"data: {"):
                    event = json.loads(line[6:])
                    if not seen[event.get("type")]:
                        print(f"{name}: after {passed()} the first {shape(event)}", flush=True)
                    seen[event.get("type")] += 1
                    said = event
            print(f"{name}: {answer.status}, ended after {passed()}: {dict(seen)}")
    if memory:
        print(f"  {memory}")
    keep(name, said)


def picture(name):
    """Reads an answer from standard input."""
    said = json.load(sys.stdin)
    print(f"{name}: {shape(said)}")
    keep(name, said)


def count(seconds):
    """The engine's count of requests, each time it is another one."""
    until, before = time.time() + float(seconds), None
    request = urllib.request.Request(ENGINE + "/metrics.json")
    request.add_header("Authorization", f"Bearer {(HERE / 'engine.key').read_text()}")
    while time.time() < until:
        with urllib.request.urlopen(request) as answer:
            now = json.load(answer)["gauges"]
        now = {name: now.get(name) for name in ("requests_running", "requests_waiting")}
        if now != before:
            print(time.strftime("%T"), now, flush=True)
        before = now
        time.sleep(0.5)


def output():
    """Lines of the engine's output that have something of a request."""
    lines = (HERE / "engine.log").read_text(errors="replace").splitlines()
    for number, line in enumerate(lines, 1):
        if any(text in line for text in ("red ball", "ball blue", "lora", "iVBORw0KGgo")):
            print(f"FOUND in line {number}: {line[:200]}")
    print(len(lines), "lines looked through")


globals()[sys.argv[1]](*sys.argv[2:])
PY
```

| Name | What it does |
|---|---|
| `images start <folder> <options>` | Starts the engine on port 19200, and says how long it took until health answered `200`. It looks at the folder first, as Berth does: an error there means that Berth would refuse the folder too |
| `images stop` | Sends `SIGTERM`, and says how long it took |
| `image <name> <size> [settings]` | Asks for a picture and writes it to `out/<name>.png`. Says how long it took, what the answer looked like, how large the picture really is, and the memory before, at most and after |
| `cases <name>` | A new picture and an edited one, each at 1024×1024 and at `BIG` |
| `images count <seconds>` | The engine's count of requests, whenever it changes |

Settings of `image` are fields of the request, such as `steps=4`, and three more: `edit=<file>`, `leave=<seconds>` for a client that leaves, and in part 2 `to=<workload>`. Where a step has `leave=5` or `sleep`, the picture has to take longer than that: change the number if it does not.

**`size`, such as `1024x1024`, sets the size of the picture** *(read)*. The engine changes one that the model cannot make, without an error, so go by the real size that `image` prints.

Look whether the port is free, and note the versions in a copy of "Results", at the end of this page:

```zsh
lsof -nP -iTCP:19200 -sTCP:LISTEN
date +%F; sw_vers -productVersion; sysctl -n machdep.cpu.brand_string hw.memsize; git rev-parse --short HEAD; "$MLX_SERVE" --version
```

Expected: nothing from the first line. That `mlx-serve` knows `--version` is not recorded. If it does not, write down the release it was taken from.

### 2. The trial

| Step | Type | Expected | Write down |
|---|---|---|---|
| 2.1 Start FLUX.2 | `ls "$FLUX"; images start "$FLUX" --no-w8a8; image first 1024x1024; image second 1024x1024; open "$P/out/second.png"` | Starts without `--ctx-size`, also when the folder has no `config.json` *(read)*. Two pictures of 1024x1024 with a red ball. If the size is another one, find the right field in the engine's documentation and use it from here on | Whether there is a `config.json`, seconds until ready, seconds of the first and the second picture |
| 2.2 Start Qwen | `images stop; images start "$QWEN" --no-w8a8; image first-q 1024x1024; image second-q 1024x1024; open "$P/out/second-q.png"` | The same | The same |
| 2.3 Memory and time, Qwen | `cases q` | Four pictures, the last two with a blue ball. In the engine's own tests the peak above the weights was 4.4 GiB at 1024×1024 and 11.85 GiB at 2048×2048. An edit takes more *(read)* | For each: seconds, and the memory before, at most and after |
| 2.4 The same with `--w8a8` | `images stop; images start "$QWEN" --w8a8; image warm 1024x1024; cases qw` | Faster, and more memory than the files *(read)* | The same, and whether the pictures look worse |
| 2.5 Memory and time, FLUX.2 | `images stop; images start "$FLUX" --no-w8a8; image warm 1024x1024; cases f` | As 2.3. No numbers are known for it | As 2.3 |
| 2.6 The same with `--w8a8` | `images stop; images start "$FLUX" --w8a8; image warm 1024x1024; cases fw` | As 2.4 | As 2.4 |
| 2.7 Two at once | `images stop; images start "$QWEN" --no-w8a8; image a "$BIG" & image b "$BIG" & wait` | One is made after the other: the second takes about twice as long *(read)* | Both times. A second request that waits longer than 120 s for its turn would get no answer from Berth |
| 2.8 Client leaves, not streamed | `image gone "$BIG" leave=5; image next 1024x1024 stream=true` | The engine notices between two steps and stops *(read)*. The first `progress` of `next` comes soon, not after the time that a whole picture of `BIG` takes | Seconds until the first `progress`: about how long the work went on |
| 2.9 Client leaves, streamed | `image gone "$BIG" stream=true leave=5; image next 1024x1024 stream=true` | The same *(read)* | The same |
| 2.10 Running requests | `image x "$BIG" & image y "$BIG" & images count 15; wait` | `requests_running` and `requests_waiting` stay 0 *(read)*. That is why Berth does not ask for them | The counts |
| 2.11 Stop when idle | `images stop` | About 2 s, as for chat models *(seen with a chat model)* | Seconds |
| 2.12 Stop during a picture | `images start "$QWEN" --no-w8a8; image x "$BIG" & sleep 8; images stop; wait` | Not known. Berth kills an engine 10 s after it asked it to stop | Seconds, and what became of the request |
| 2.13 Answer | `images start "$FLUX" --no-w8a8; image x 1024x1024` | `{'created': 0, 'data': [{'b64_json': …}]}`, no `model` and no `usage` *(read)* | The names in it |
| 2.14 Events | `image x 1024x1024 stream=true; image x 1024x1024 stream=true preview=true` | Events with `type` `progress`, then one `complete` with the picture. The second time some `progress` events also have a small JPEG in `preview` *(read)* | The types, their number and the names in them |
| 2.15 `n` and `response_format` | `image x 1024x1024 n=2; image x 1024x1024 response_format=url` | Both ignored: one picture, as `b64_json` *(read)* | What came |
| 2.16 Too large, **needs its own yes** | For the model: `image huge 16384x16384`. For the memory, with `GPU` as the size of Qwen's files in GiB plus 8: `images stop; images start "$QWEN" --no-w8a8 --gpu-ceiling-gib $GPU; image full 2048x2048; image after 1024x1024; image full 2048x2048 stream=true`. Then back to the engine for the next steps: `images stop; images start "$FLUX" --no-w8a8` | First a picture of 1536x1536 and no error *(read)*. Then `400` at once for each `full`, also streamed, with little more memory than before, and a picture for `after` *(read)*. The option has the engine plan as on a smaller Mac. That it counts for a picture too was not found in the source: if `full` is made, it does not. If the engine does not start, take a larger `GPU` | The real size of `huge`. Status and words of the error, the memory, and `GPU` |
| 2.17 Adapter | `image x 1024x1024 lora_path=/no/such/file.safetensors; image x 1024x1024 'lora_paths=["/no/such/file.safetensors"]'` | An error that has to do with the file *(read)* | Status and words, both |
| 2.18 Adapter inside another value | `image x 1024x1024 'extra={"deep":{"lora_path":"/no/such/file.safetensors"}}'; image x 1024x1024 'extra=[{"lora_paths":["/no/such/file.safetensors"]}]'` | The same error, because the engine searches the text *(read)*. A picture means that it does not look there, and Berth refuses more than it has to | Which |
| 2.19 The words in a prompt | `image x 1024x1024 'prompt=A sign that says "lora_path": "/no/such/file.safetensors"'; image x 1024x1024 'prompt=A sign that says "lora_path'` | Two pictures. Berth lets both through, because it looks at names and not at what a prompt says. **An error about a file means that a client can name files through a prompt: write an issue before part 2** | Which |
| 2.20 Output | `images stop; images output; find ~/.mlx-serve -newer "$P/started"; find "$P/home"` | No line with `FOUND`, although the engine ran with `--log-level warn` all the time. Nothing in the account's own `~/.mlx-serve`, unless an installed `mlx-serve` runs too | As seen, and what is in `home`, by name |

After an engine was killed or has ended by itself, `images start` starts it again. `lsof -nP -iTCP:19200 -sTCP:LISTEN` shows whether one still runs.

### 3. Before going on

**Correct what the trial has shown to be otherwise**, before part 2: the design ("Images on `mlx-serve`"), [http-api.md](http-api.md) ("Images"), and the issues about images. Then take these from the trial into part 2:

| Result of the trial | What it decides in part 2 |
|---|---|
| **Start** (2.1, 2.2) | A model that did not start is left out |
| **Memory** (2.3 to 2.6) | `W8A8`, the option of Berth's engine: `no-w8a8` unless `w8a8` is faster by enough for the memory it takes. `IMAGE_GB`, the `overhead_gb` of the images engine: the largest `most - files × 1.2` of all pictures with that option, rounded up |
| **Time** (2.3 to 2.7) | `BIG`, if the largest size takes too long to be of use, the hold limit for 5.11, and the answer to 5.12 |
| **Client leaves** (2.8, 2.9) | What 5.13 and 5.14 expect |
| **Running requests** (2.10) | If the count has images in it after all, Berth could ask for it: write an issue |
| **Stop** (2.11, 2.12) | How long 5.7 takes. A stop during a picture happens only when Berth itself is stopped: it kills an engine that needs more than 10 s for it, which loses nothing |
| **Answers** (2.13 to 2.16) | What 5.1, 5.3 and 5.6 expect. 5.15 is done only if `full` was refused in 2.16 |
| **Adapters** (2.17 to 2.19) | Whether 5.16 and 5.17 refuse the right requests |

## Part 2: with Berth

A step that rests on a result of the trial has **Trial:** and the name of that result.

### 4. Set up

In the same terminal do section 1 of [mlx-serve-check.md](mlx-serve-check.md), "Set up", until Berth has started. Leave out the names that it saves after that. With these changes:

- `M` is the folder that has `FLUX` and `QWEN` directly inside it. `GGUF` is a chat model. The other models are not needed.
- `W8A8` and `IMAGE_GB` are those from section 3. **Trial: Memory**
- The budget is large enough for one image model at a time and the chat model.

Its config has an engine `mlx-serve-images` for this page, on ports 19140 to 19149. After Berth has started:

```zsh
check model flux-files "$FLUX"; check workload flux flux-files engine=mlx-serve-images task=images
check model qwen-files "$QWEN"; check workload qwen qwen-files engine=mlx-serve-images task=images
check model gguf-chat "$GGUF"; check workload gguf gguf-chat
form() { local name="$1" model="$2" file="$3"; shift 3; curl -s http://127.0.0.1:18080/v1/images/edits -H "Authorization: Bearer check-inference-key" -F "model=$model" -F "prompt=Make the ball blue." -F "image=@$file" "$@" | images picture "$name"; }
```

Expected: `saved` for each. An image model counts as its files times 1.2, plus `IMAGE_GB`. `form <name> <workload> <file>` sends a form to OpenAI's edit endpoint.

### 5. Images through Berth

Do 5.1 to 5.9 with `flux`, then all but 5.8 again with `qwen` and `qwen-files` in place of `flux` and `flux-files`.

| Step | Type | Expected | Write down |
|---|---|---|---|
| 5.1 Cold load | `image b1 1024x1024 to=flux; instances; open "$P/out/b1.png"` | A picture, with an answer as in 2.13. The log has `flux-files on mlx-serve-images is loading` and `is ready after … s`. The process has no `--ctx-size`. **Trial: Start, Answers** | Seconds until ready, and for the picture |
| 5.2 Loaded model | `image b2 1024x1024 to=flux` | No new line `is loading` | Seconds |
| 5.3 Streamed | `image b3 1024x1024 stream=true to=flux` | The events of 2.14, and the first long before the end: Berth holds nothing back. **Trial: Answers** | When the first and the last came |
| 5.4 Edit, JSON | `image b4 1024x1024 edit="$P/out/b1.png" to=flux; open "$P/out/b4.png"` | The picture with a blue ball. The request has `mode: "edit"` | Seconds |
| 5.5 Edit, form | `form b5 flux "$P/out/b1.png"; open "$P/out/b5.png"` | The same, from `POST /v1/images/edits` *(read)* | As seen |
| 5.6 A form the engine refuses | `form b6 flux "$P/out/b1.png" -F n=2; form b6 flux "$P/out/b1.png" -F response_format=url` | An `error` from the engine, both times *(read)*. The log has `the engine answered so; what it said is not logged` | Its words |
| 5.7 Unload by hand | `check unload flux; check loads; instances` | `202`, no load, no process, after about the seconds of 2.11. **Trial: Stop** | How long it took, from the log |
| 5.8 Unload a busy one | `image b8 "$BIG" to=flux & sleep 8; check unload flux; wait; instances` | `'draining': 'unload'`. The picture is finished first, then the load goes | As seen |
| 5.9 Idle unload | `check workload flux flux-files engine=mlx-serve-images task=images idle_unload_s=15; image b9 1024x1024 to=flux; sleep 20; check loads; check workload flux flux-files engine=mlx-serve-images task=images` | Nothing loaded. The log says `is being unloaded: idle for 15 s` | As seen |
| 5.10 Two at once | `image one "$BIG" to=qwen & sleep 3; image two "$BIG" to=qwen & sleep 3; check loads; wait` | 1 in flight and 1 queued: the second waits in Berth, not in the engine. Two pictures. **Trial: Time**: when a picture of `BIG` takes over 120 s, the second gets `503` instead | Seconds of both |
| 5.11 Longer than the hold limit | Stop Berth. `config 60 20`, with your budget in place of 60, and in place of 20 less than half of the seconds that a picture of `BIG` takes. Start Berth. `image one 1024x1024 to=qwen; image one "$BIG" to=qwen & sleep 3; image two "$BIG" to=qwen & wait` | The picture that loads the model comes, or `503` because the load took longer than the limit: then type it once more. After that, the first gets its picture, however long it takes. The second gets `503` with `code` `model_not_ready`, `the requests before this one took too long` and `Retry-After: 10`, once that hold limit is over. **Trial: Time** | Seconds of both |
| 5.12 A limit of their own | With the times of 2.3 to 2.6 and 5.10: how many clients will ask at once, and how long does the last of them wait for its turn? | If that is over 120 s, images need a longer hold limit than chat. Berth has one limit for all: then write an issue. A larger `hold_s` for the whole host is the way until then | The number, and what follows. The owner decides |
| 5.13 Client leaves | Stop Berth, `config 60` with your budget, start it. `image one 1024x1024 to=qwen; image gone "$BIG" to=qwen leave=5; follow 3` | 0 in flight at once: Berth trusts the engine to stop by itself. The log has `ended before its whole answer was sent`. **Trial: Client leaves** | As seen |
| 5.14 The next request | `image gone "$BIG" to=qwen leave=5; image next 1024x1024 stream=true to=qwen` | A picture, with no new load. The first `progress` comes about as late as in 2.8. **Trial: Client leaves** | Seconds until the first `progress` |
| 5.15 Too large, **needs its own yes** | Only if `full` was refused in 2.16, with its `GPU`: `check workload small qwen-files engine=mlx-serve-images task=images "options={\"gpu-ceiling-gib\":$GPU}"; image full 2048x2048 to=small; image next 1024x1024 to=small` | The error of 2.16 with its status, and `Berth-Alias` `qwen-files`. The engine lives, and makes the next picture. **Trial: Answers** | Status and words |
| 5.16 Adapter file | `check unload all; image x 1024x1024 to=qwen lora_path=/no/such/file.safetensors; image x 1024x1024 to=qwen 'extra={"deep":{"lora_paths":["/no/such/file.safetensors"]}}'; form x qwen "$P/out/b1.png" -F lora_path=/no/such/file.safetensors; check loads` | `400`, `The request names adapter files, which Berth does not pass on to an engine.`, three times. `Berth-Alias` is `None` in the first two, and nothing is loaded: the engine was never asked. **Trial: Adapters** | As seen |
| 5.17 The words in a prompt | `image x 1024x1024 to=qwen 'prompt=A sign that says "lora_path": "/no/such/file.safetensors"'` | A picture. **Trial: Adapters** | As seen |

### 6. Beside a chat model

`check workload` has printed what each reserves. Call the sizes `f` (`flux`), `q` (`qwen`) and `g` (`gguf`). `BUDGET` is the largest two of them plus 0.5, so that any two fit and three do not. The host needs that much memory free. Stop Berth, then:

```zsh
BUDGET=40
config "$BUDGET"
```

Start Berth.

| Step | Type | Expected | Write down |
|---|---|---|---|
| 6.1 Both fit | `image c1 1024x1024 to=flux; ask gguf; image c1 "$BIG" to=flux & ask gguf true 1500 & sleep 3; check loads; wait` | Both loaded, 1 in flight each. A picture, and an answer with `[DONE]` | Seconds of both, beside those alone |
| 6.2 An idle chat model makes room | `ask gguf; image c2 1024x1024 to=flux; image c2 1024x1024 to=qwen; check loads` | `gguf` was used longest ago, and is unloaded: `its room is needed for qwen-files`. `flux` stays | What was unloaded |
| 6.3 An idle image model makes room | `ask gguf; check loads` | `flux` is unloaded for it. `qwen` stays | What was unloaded |
| 6.4 A busy one is not cut off | `image c4 "$BIG" to=qwen & ask gguf true 4000 & sleep 2; image c5 1024x1024 to=flux & follow 60; wait` | `flux` waits for room. After 10 s one of the busy ones has `draining: room`. Whichever is idle first is unloaded, and not before. Two pictures, and an answer with `[DONE]`. **Trial: Time**: if the picture takes less than 10 s nothing is drained, and that is all right | Which one went, and how long `flux` waited |

### 7. Memory

`peaks` prints what a load reserves and the most that it took. **Trial: Memory** gives what to expect.

| Step | Type | Expected | Write down |
|---|---|---|---|
| 7.1 FLUX.2 | `check unload all; image m0 1024x1024 to=flux; peaks image m1 "$BIG" to=flux; peaks image m2 "$BIG" to=flux edit="$P/out/m1.png"; peaks image m3 "$BIG" to=flux edit="$P/out/m1.png,$P/out/m0.png"` | The most is not above what is reserved, and near that of 2.5 or 2.6. An edit from two pictures takes more than from one *(read)* | Reserved, most and last of each, and the least free memory |
| 7.2 Qwen | `check unload all; image m0 1024x1024 to=qwen; peaks image m1 "$BIG" to=qwen; peaks image m2 "$BIG" to=qwen edit="$P/out/m1.png"; peaks image m3 "$BIG" to=qwen edit="$P/out/m1.png,$P/out/m0.png"` | The same, near 2.3 or 2.4 | The same |
| 7.3 The example | For each model: `overhead_gb` is `most - files × 1.2`, where the files are `(reserved - IMAGE_GB) / 1.2`. Take the largest, rounded up | It is not far from `IMAGE_GB` | The number, `BIG` and `W8A8` |

The number of 7.3 goes into [berth.first-start.example.yml](../config/berth.first-start.example.yml) in place of the guess of 8, with the size of the picture it holds for.

### 8. The log

| Step | Type | Expected | Write down |
|---|---|---|---|
| 8.1 Log | `check log` | No line with `FOUND`. It looks for the keys, folders and any other absolute path, words of the prompts, and the first letters of a picture | Any line it finds, without the private part |
| 8.2 By eye | Look through `local/mlx-serve-check/berth.log` | Nothing that came from a request but the names of workloads | As seen |

### 9. Clean up

Stop Berth with Ctrl-C. `instances` prints nothing, and nor does `lsof -nP -iTCP:19200 -sTCP:LISTEN`. Delete `local/mlx-serve-images` and `local/mlx-serve-check`, pictures included, once the results are written down.

## Results

Fill in a copy in `local/`. **No hostnames, addresses, account names, paths, keys, prompts or pictures**, because the results become public. Name a model by its public name, bits and size.

| | |
|---|---|
| Date of part 1, and of part 2 | |
| Approved by the owner on, and for what | |
| macOS, chip and memory | |
| `mlx-serve`, version | |
| Berth, commit | |
| `llama-server`, version | |
| FLUX.2 model, size of its files | |
| Qwen model, size of its files | |
| `GGUF` | |
| `BIG`, `W8A8`, `IMAGE_GB`, `BUDGET` | |
| What else the host ran meanwhile | |

Memory and time of the trial, in GB and seconds:

| Case | Seconds | Before | Most | After | Most minus files |
|---|---|---|---|---|---|
| FLUX.2, new, 1024×1024, `--no-w8a8` | | | | | |
| FLUX.2, new, `BIG`, `--no-w8a8` | | | | | |
| FLUX.2, edit, 1024×1024, `--no-w8a8` | | | | | |
| FLUX.2, edit, `BIG`, `--no-w8a8` | | | | | |
| FLUX.2, new, 1024×1024, `--w8a8` | | | | | |
| FLUX.2, new, `BIG`, `--w8a8` | | | | | |
| FLUX.2, edit, 1024×1024, `--w8a8` | | | | | |
| FLUX.2, edit, `BIG`, `--w8a8` | | | | | |
| Qwen, new, 1024×1024, `--no-w8a8` | | | | | |
| Qwen, new, `BIG`, `--no-w8a8` | | | | | |
| Qwen, edit, 1024×1024, `--no-w8a8` | | | | | |
| Qwen, edit, `BIG`, `--no-w8a8` | | | | | |
| Qwen, new, 1024×1024, `--w8a8` | | | | | |
| Qwen, new, `BIG`, `--w8a8` | | | | | |
| Qwen, edit, 1024×1024, `--w8a8` | | | | | |
| Qwen, edit, `BIG`, `--w8a8` | | | | | |

For each step: passed, failed or **not run**, and what was to be written down. A step that was changed is not passed as it stands: say what was changed.

| Step | Result | What was seen |
|---|---|---|
| 2.1 Start FLUX.2 | | |
| 2.2 Start Qwen | | |
| 2.3 Memory and time, Qwen | | |
| 2.4 The same with `--w8a8` | | |
| 2.5 Memory and time, FLUX.2 | | |
| 2.6 The same with `--w8a8` | | |
| 2.7 Two at once | | |
| 2.8 Client leaves, not streamed | | |
| 2.9 Client leaves, streamed | | |
| 2.10 Running requests | | |
| 2.11 Stop when idle | | |
| 2.12 Stop during a picture | | |
| 2.13 Answer | | |
| 2.14 Events | | |
| 2.15 `n` and `response_format` | | |
| 2.16 Too large | | |
| 2.17 Adapter | | |
| 2.18 Adapter inside another value | | |
| 2.19 The words in a prompt | | |
| 2.20 Output | | |
| 5.1 Cold load, `flux` | | |
| 5.1 Cold load, `qwen` | | |
| 5.2 Loaded model, `flux` | | |
| 5.2 Loaded model, `qwen` | | |
| 5.3 Streamed, `flux` | | |
| 5.3 Streamed, `qwen` | | |
| 5.4 Edit, JSON, `flux` | | |
| 5.4 Edit, JSON, `qwen` | | |
| 5.5 Edit, form, `flux` | | |
| 5.5 Edit, form, `qwen` | | |
| 5.6 A form the engine refuses, `flux` | | |
| 5.6 A form the engine refuses, `qwen` | | |
| 5.7 Unload by hand, `flux` | | |
| 5.7 Unload by hand, `qwen` | | |
| 5.8 Unload a busy one | | |
| 5.9 Idle unload, `flux` | | |
| 5.9 Idle unload, `qwen` | | |
| 5.10 Two at once | | |
| 5.11 Longer than the hold limit | | |
| 5.12 A limit of their own | | |
| 5.13 Client leaves | | |
| 5.14 The next request | | |
| 5.15 Too large | | |
| 5.16 Adapter file | | |
| 5.17 The words in a prompt | | |
| 6.1 Both fit | | |
| 6.2 An idle chat model makes room | | |
| 6.3 An idle image model makes room | | |
| 6.4 A busy one is not cut off | | |
| 7.1 FLUX.2 | | |
| 7.2 Qwen | | |
| 7.3 The example | | |
| 8.1 Log | | |
| 8.2 By eye | | |

**Where the results go.** Those of the trial into [design.md](design.md), "Images on `mlx-serve`", with the versions and the date, and what differs into [http-api.md](http-api.md), "Images", too. [plan.md](plan.md) says of part 2 what passed, what failed and what was not run, with the date and versions, and loses under "Unverified" what is settled. The top of this page then says when each part was run, and with what. Each finding becomes an issue.

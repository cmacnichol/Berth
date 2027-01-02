# Changelog

What each release of Berth does, for the people who run it. [CONTEXT.md](CONTEXT.md) defines the terms. The reasons are in [docs/design.md](docs/design.md), and every change by date is in [docs/plan.md](docs/plan.md), "What changed".

## 1.0.0rc4 (2027-01-02)

The third candidate for 1.0 with a tag. This section is what is new since `1.0.0rc3`. What 1.0 does as a whole is in the section of [1.0.0rc2](#100rc2-2026-12-29).

**No host config has to change for Berth to start.** Look at "Coming from 1.0.0rc3" before you update all the same, above all with `memory.keep_free_gb`, a tight memory budget, Splash, or speech on CrispASR or `mlx-serve`.

### New

- **A model gets the context length that it supports, without anybody setting one**: the length it was made for, or the longest that fits in the memory budget when it is loaded alone. On Splash the engine picks the length when it loads the model, for every model, and the State page shows it then. On `mlx-serve` it holds for models of a catalog that says both what the model was made for and how much memory a token takes. ModelHarbor does not say the second yet (its issue 464), so until then, and for registered models, the engine's default is used as before. The form of a workload or model default says what is supported and what bounds it ([The context length](docs/configuration.md#the-context-length)). Run with a real Splash, not yet with a real `mlx-serve`.
- **On `llama-server` a chat model gets all the context that fits in the memory free when it is loaded**, up to its supported length or the one you set, and nothing is unloaded for more. When a longer conversation comes, it is loaded again with a longer context once it is idle. This needs the catalog's memory for a token too, which ModelHarbor does not send yet. One such model can then take the whole budget, so that two used in turns unload each other: give them a shorter `context_length` or a `memory_gb` to keep both loaded. The State page shows the context that a load has now ([The context length](docs/configuration.md#the-context-length)). Run on macOS with models of up to 64 GB and a fake catalog.
- **Loaded models count as the memory they use, also for long conversations.** Until now a model had one fixed size, which did not have the context in it. Now Berth measures each second while a request runs and counts what the engine takes beyond that size, and less again afterwards. So a single model can grow into all the memory that the budget and `keep_free_gb` leave. When memory runs short, idle models are unloaded at once, no more than needed, and an event says for whom. Resident models and those with a request in flight stay, and a running answer is never cut off ([Memory](docs/configuration.md#memory)).
- **On `mlx-serve`, Basalt and oMLX, Berth makes room for a long prompt before it forwards it**, and on `llama-server` the context counts from the load, once the catalog says how much memory a token takes. ModelHarbor does not say so yet (its issue 464). Until then, and for registered models, growth is only measured. The State page shows how much of a model's reserved memory is for requests, and the management API has it as `context_bytes`.
- **A model can be kept loaded unless its memory is needed**: the new setting `keep_loaded` of a workload or model default has the values `no`, `when_possible` and `always`. `always` is what `resident: true` was. With `when_possible` the model is loaded when Berth starts if there is room, is not unloaded for idleness, is the last to go when others need memory, and comes back by itself once there has been room for it for `drain_after_s` (30 s). Nothing is unloaded for that, and it makes no other workload unavailable. The State page says why such a model is not loaded now ([Keeping a model loaded](docs/configuration.md#keeping-a-model-loaded)). Not yet run with a real engine.
- **A GGUF model whose per-layer embedding ("n-gram") table is a file of its own** can be served from the catalog, on a `llama-server` engine ([what it is given](docs/configuration.md#the-llama-server-support-profile)). On any other engine it is unavailable, with the reason. Berth now tells the catalog which kinds of files it knows, and the catalog has to know this one too: until ModelHarbor has its issue 378, it lists no such model. The table counts in full in the memory budget, but for the case below. Not yet run with a real model. No host config needs a change.
- **A large per-layer embedding table takes no room in the memory budget where `llama-server` reads it from the file when it needs it.** The catalog has to say how large it is, which ModelHarbor does with its issue 377, and the program has to be `llama-server` v0.7.0 or later. On Linux and Windows the table still counts, unless a custom option says `lazy-mode: "on"`, and so it does in any other doubt ([Memory](docs/configuration.md#memory)). Not yet run with a real model.
- **A speech model on CrispASR can have its codec in a file of its own**, such as Qwen3-TTS or Orpheus. Name it at the field "Codec" of a registered model, or link it in the catalog, which needs ModelHarbor's issue 471. It may be in another folder, and counts in the memory budget ([what it is given](docs/configuration.md#the-crispasr-support-profile)). Not yet heard from a real model: the Qwen3-TTS files of `Serveurperso/Qwen3-TTS-GGUF` are not made for CrispASR, and Berth says so when one fails to load.
- **A voice folder for CrispASR**, `voices` in `data_dir`, for voice files and for recordings of people whose voice is copied. Only Berth's account can read it, and Berth opens and changes nothing in it ([Voices of CrispASR](docs/configuration.md#voices-of-crispasr)).

### Changed and fixed

- **A context length that you set is no longer refused for being above the engine's maximum.** Berth uses it, and shows a warning when it is above what the model was made for or seems not to fit in the memory. The engine's "Longest context length" can be left empty, and only limits what Berth chooses by itself.
- **Requests get memory in the order in which they came, across all models.** When a request needs the room of a busy model, that is drained at once and no longer after 30 s: its running requests finish, and later ones wait. Nothing that came later takes memory that an earlier request needs, and requests that fit together run together. **Two models that do not fit together, used in turns, are therefore loaded again each time.** The State page says which models a request waits for. `drain_after_s`, now "Wait for free memory" on the Settings page, is left for free memory that is low and for models that come back by themselves ([Memory](docs/configuration.md#memory)). Run on macOS with two large models.
- **With `memory.keep_free_gb`, idle models are also unloaded when nothing waits.** When less than that has been free for `drain_after_s` (30 s), one idle model goes, and another one only after that time again. It ends when an unload does not help. An event says which model went and why. Resident models and those with a request in flight stay ([Free memory](docs/configuration.md#free-memory)). Seen on macOS with one idle model that went.
- **A speech or transcription model counts with its full size only while it has a request.** Between requests it counts as what it really has, so 12.9 GB for Kokoro on `mlx-serve` no longer keep other models out all the time. For a request the full size is reserved first, which can unload idle models or make the request wait.
- **On CrispASR, `voice` can only name one voice**, in a request or an engine profile. Berth refuses a path, the ending of a file and a link that leads out of the voice folder. The model itself is no longer listed as a voice.
- **A speech model that is known to need a codec and has none is unavailable, with the reason.** Until now Orpheus, Zonos and Chatterbox loaded without it and then failed on each request.
- **A wrong client name for an inference key now says what is wrong with it**, such as a space: on the Keys page at the field "Client" before anything is sent, and in the answer of the management API, which no longer begins with `key:`. A key file of the host config gives the same reasons. What a name may have is as before. The Keys page no longer cuts a name after 40 characters, but refuses it.
- **On macOS, Berth stops within about 50 s and leaves no engine running**, also when an engine hangs during an answer. launchd gives a service 60 s at most, and Berth could need more than 100 s: it was then ended first, and the engine kept its memory until the next start. Running answers now get 15 s there instead of 30 s, and engines the rest. Unloading a model while Berth runs on is as before, and so are Linux and Windows ([Stopping](docs/configuration.md#stopping)).
- **On macOS, a start that finds an engine left behind by an earlier Berth answers after about 10 s**, not 60 s, when that engine hangs. A model on a one-model engine may wait up to 10 s more, until Berth knows whether the memory came back.
- **On macOS, the file of an unloaded model counts as free memory again** (issue 189). Until now the free memory that Berth showed could stay too low by gigabytes after a `llama-server` with a mapped model file had ended, and with `memory.keep_free_gb` that could hold a load back or unload an idle model without need. **It could also be far too high**: some minutes after its last request, a loaded model that maps its file counted as free, and no longer does. An oMLX has to run under the same account as Berth for it ([Free memory](docs/configuration.md#free-memory)).
- `ExitTimeOut` in the launchd example is now 60, the most that macOS gives. A higher number in an installed service does no harm.
- **The example host config reserves enough memory for speech and transcription on `mlx-serve`.** Both take far more while they answer than the numbers of `1.0.0rc3` reserved, so the loaded models could use more than the memory budget. The new numbers are measured: `overhead_gb: 12.5` for speech and `7` for transcription, in place of 2.
- **The State page shows the version of each engine without a loaded model**, also right after Berth has started, and that of Splash and CrispASR for the first time. Berth runs each program with `--version` for it, when it starts and when the program file has changed, so an update shows within a minute. A loaded model that still runs an older program shows that older version. When there is none, the page says "The program did not say", or "Not known yet". **The column "Blocked options read from" is gone**: it was about Berth's own lists and was easily taken for the installed version. The management API still has it, and the new field `version_missing` ([docs/http-api.md](docs/http-api.md)). No host config needs a change.

### Coming from 1.0.0rc3

| It concerns | What to do |
|---|---|
| `context_length.max` of an engine | It is kept, and still limits what Berth chooses. **Empty "Longest context length" on the Engines page** to let models have their own length. It no longer stops a workload from asking for more |
| Workloads on Splash without a context length | They get the length that Splash picks, mostly a longer one than the engine's default. An engine that has a `context_length.max` mostly keeps its default until the catalog sends the memory of a token: remove the maximum to let Splash pick. To keep a length, set it in the workload or the model default |
| Chat workloads on `llama-server`, with and without a context length | Nothing until the catalog sends the memory of a token. Then the length, set or supported, is the most, and each load gets what fits. With a `memory_gb` and no length set, the context is what fits in that |
| Workloads on `mlx-serve` without a context length | Nothing until the catalog sends the memory of a token. Then they get the supported length, mostly a longer one, and are loaded again once. To keep a length, set it in the workload or the model default |
| `memory.keep_free_gb` | **Look at the free memory on the State page.** When it is often below this number, idle models now go for it. Lower the number, or use `keep_loaded: always` for a model that has to stay |
| Two or more models that do not fit in the memory budget together and are used at the same time | They now take turns request by request, each time with a load. **Raise the budget where the host has the memory, or choose models that fit together.** A higher `drain_after_s` no longer delays this |
| `drain_after_s` | Nothing has to change. It no longer says when a busy model is drained. If you had it at `hold_s` or above to keep busy models from being drained, give those that must stay `keep_loaded: always` |
| A tight memory budget, or a low `memory_gb` or `overhead_gb` | **Look at the State page while your usual requests run.** What a model takes beyond its size now counts, so idle models can go earlier than before, and while more is used than the budget has, new requests wait until the running ones are done. If that happens often, raise the budget where the host has the memory, or keep fewer models loaded |
| Voice files for CrispASR beside a model, such as Kokoro's | **Copy them into `voices` in `data_dir`**, on the inference host itself. Berth makes the folder at its start when there is a `crispasr` engine. Beside the model they are not found by their name any more. Leave the files of a catalog where they are, on every storage tier: a file that is moved away is missing in the catalog's copy. The model and Kokoro's default voice stay beside each other |
| A speech model on CrispASR with its codec copied beside it | Name the codec at the field "Codec" of the model. Without that, Qwen3-TTS, Orpheus, Zonos and Chatterbox are unavailable |
| `resident` in a workload, a model default, an export or an engine's `settings` | Nothing. `true` is read as `keep_loaded: always` and `false` as `no`, and an engine that allows `resident` allows `keep_loaded`. Berth writes the new name when something is edited |
| A program that reads the entries, the settings or `GET /api/v1/host` | They have `keep_loaded` where they had `resident`: in a `profile`, in an engine's `settings` and in `setting_defaults`. Each load in state, `served` of an entry, and the state that the catalog reads have both. What a program sends may still be `resident` |
| An `mlx-serve` engine for speech with `overhead_gb: 2` from the example | Set it to 12.5 on the Engines page. That covers Kokoro at normal speed, for texts of any length up to the 4,096 characters that were tried. The model then counts as 12.9 GB while it has a request, so check that the memory budget has room. Slower speech needs a `memory_gb` ([An `mlx-serve` engine for speech](docs/configuration.md#an-mlx-serve-engine-for-speech)) |
| An `mlx-serve` engine for transcription with `overhead_gb: 2` from the example | Set it to 7. That covers `Qwen3-ASR-0.6B-8bit` for recordings of up to 4 minutes, and counts as 8.2 GB. Longer ones need a `memory_gb` ([An `mlx-serve` engine for transcription](docs/configuration.md#an-mlx-serve-engine-for-transcription)) |

### Before you go back to 1.0.0rc3

Follow [Go back](docs/configuration.md#go-back). `1.0.0rc3` does not know `keep_loaded`. It does not start with a `workloads.json` that has it, and does not use an engine in `settings.json` that allows it. Berth has written it when an entry or the settings were edited, or when this was the first version that ran here. With Berth stopped, search both files in `data_dir`:

- **`workloads.json`**: replace `"keep_loaded": "always"` with `"resident": true` and `"keep_loaded": "no"` with `"resident": false`, and take out `"keep_loaded": "when_possible"`, with the comma that is then too many.
- **The codec of a registered model**: take out `"codec"` in the `files` of each, with the comma that is then too many, or empty the field "Codec" before you stop Berth. `1.0.0rc3` does not start with one.
- **`settings.json`**: replace `"keep_loaded"` with `"resident"` in the `settings` of each engine. The host config too, if you wrote it there.
- **The maximum of a context length**: `1.0.0rc3` needs `"max"` in the `context_length` of each engine in `settings.json`, and in the host config if you wrote it there. Put a number where it is `null` or missing. A workload or model default that asks for more than it is unavailable in `1.0.0rc3`.
- **Voice files for CrispASR** are needed beside their models again. Copy back what is not there any more.

### Not checked with a real engine

The code of this candidate ran on macOS 27.2.1 on 2027-01-01 from its source, beside the installed Berth, with a stand-in for the catalog and models of up to 64 GB. It started with the files of a `1.0.0rc3`, and that started again after the steps above. On 2027-01-02 the built package was installed alone there, in a folder of its own and not as a service, and did the same with models of up to 16 GB. What follows has only been checked with the stand-ins of the tests, or only in part. The lists of [1.0.0rc3](#100rc3-2026-12-31) and [1.0.0rc2](#100rc2-2026-12-29) still hold for the rest.

- **The memory of a token from a real catalog.** ModelHarbor does not send it yet (its issue 464). Until it does, `llama-server` and `mlx-serve` go on with the engine's default length, and nothing of what they do with longer ones takes effect.
- **A dense model on `mlx-serve` can take more than Berth counts for a moment.** One of 20 GB was up to 8.5 GB above it for about 2 s, at the end of a long prompt. Leave room for that with `memory.keep_free_gb`.
- **Low free memory when nothing waits**: an unload that does not help, and a host that is really short of memory.
- **`keep_loaded: when_possible`**: that such a model comes back by itself.
- **Speech and transcription**: how their memory is reserved for a request and given back.
- **A table for embeddings in a file of its own, and a codec in a file of its own**: no model of either kind has answered behind Berth.
- **Splash**: families other than Qwen4-35B-A3B and Muse-Glimmer 1.5 30B, and two of its processes at once.

## 1.0.0rc3 (2026-12-31)

The second candidate for 1.0 with a tag. This section is what is new since `1.0.0rc2`. What 1.0 does as a whole is in the section of [1.0.0rc2](#100rc2-2026-12-29).

**One kind of host config needs a look before you update**: one that still has `openid_connect`. See "Coming from 1.0.0rc2".

### New

- **Speech from text**, at OpenAI's `POST /v1/audio/speech`: a model with the new task `speech`, on CrispASR, oMLX or `mlx-serve`. On `mlx-serve` it needs an engine of its own with `tasks: [speech]` ([An `mlx-serve` engine for speech](docs/configuration.md#an-mlx-serve-engine-for-speech)), and an oMLX needs its part for audio ([Speech on oMLX](docs/configuration.md#speech-on-omlx)). The sound reaches the client as the engine makes it ([what differs from OpenAI](docs/http-api.md#speech)).
- **Recordings to text**, at OpenAI's `POST /v1/audio/transcriptions`: the task `transcription`, on CrispASR, oMLX, or an `mlx-serve` engine of its own with `tasks: [transcription]` ([what a request may ask](docs/http-api.md#transcription), [the engine](docs/configuration.md#an-mlx-serve-engine-for-transcription)). `/v1/models` gives such names `transcription` in `output_modalities`.
- **CrispASR**, an engine for speech and transcription with GGUF models: add an engine of type `crispasr` ([The CrispASR support profile](docs/configuration.md#the-crispasr-support-profile)). It reads M4A, FLAC and MP3, writes MP3, AAC and Opus, and gives subtitles. For a few features it downloads a small helper model by itself, once ([which](docs/configuration.md#helper-models-of-crispasr)). Its speech carries an inaudible mark that says it was made by AI, which `no-watermark` leaves out of WAV and MP3.
- **The web UI shows how Berth is used.** A new Usage page shows the hourly totals of tokens and requests. The State page lists the last 10 requests with their input and output tokens, and each load the output tokens per second of its last streamed chat request. The management API gives the last 1,000 requests with `GET /api/v1/requests` ([Recent requests](docs/http-api.md#recent-requests)). Berth keeps them in memory only and forgets them when it ends. **Whoever has the admin key can now see which client sent which request and when.**
- **The Keys page makes keys for you.** The form for a new inference key has a random one in it, with a Copy button, and **Generate** makes one when you replace an inference key or set the catalog's token. After saving it stays on the page until you dismiss it or leave: copy it before that, because Berth cannot show it again ([Keys that Berth keeps](docs/configuration.md#keys-that-berth-keeps)). A key of your own still works.
- **A client such as OpenCode 2.x can find the chat models by itself**, with their context length: each name in `/v1/models` also has `context_length` and `architecture.output_modalities`, as in OpenRouter's model list ([the fields, and what to set in OpenCode](docs/http-api.md#with-an-inference-key)). The other fields are as before.
- **OpenID Connect can be set up in the host config alone**, for example by a script: `openid_connect` there now goes before the web UI at every start, and the new `client_secret_file` names a file with the client secret ([OpenID Connect in the host config](docs/configuration.md#openid-connect-in-the-host-config), with [examples](docs/configuration.md#openid-connect-examples) for Keycloak, Authentik and a Docker secret).
- **The State page says when an oMLX is short of memory**, with what that means: at `soft` it lets no new requests begin and unloads idle models, and at `hard` it can also abort requests. State in the management API has `memory_pressure` for each such engine, and a change to `hard` is a recent event. Berth loads and answers as before.
- **The management API shows the length each model of the catalog was made for**, as `context_length`, when the catalog sends it. It changes no load. ModelHarbor sends it since its `1.0.0rc6`.

### Changed and fixed

- **The warning about the GPU limit of macOS gives a highest value to set**, 95 % of the host's memory, and suggests raising the limit only when that helps. `berth check` and the State page also warn when the limit is above that value. Berth now reads the limit again while it runs, so a change needs no restart. It is still only a warning ([The GPU limit of macOS](docs/configuration.md#the-gpu-limit-of-macos)).
- **A model that Basalt cannot load now fails at once**, with `Basalt could not load the model`, and not only after `start_timeout_s`.
- **Fixed**: with oMLX, a request could get `503` although oMLX had recovered, when an older question for its models ran into its time limit just then.
- **Fixed**: a model or workload moved from Splash to another engine could not be saved with its prompt cache set to `off`. Every engine now takes `off`, and one that has no such setting ignores it. A workload can also undo a `persistent` of its model default that way.

### Coming from 1.0.0rc2

| It concerns | What to do |
|---|---|
| A host config with `openid_connect` | **Look at it before you update.** `1.0.0rc2` took it over at its first start and did not use it after that. Now it counts again, before what is set in the web UI. Take it out to go on with what is set there |
| A launchd service | Nothing to change, but know this: **macOS gives Berth at most 60 s to stop**, since 26.4 and whatever `ExitTimeOut` says. It is the same with `1.0.0rc2`, whose documents said that 150 helps. Only an engine that hangs during an answer needs longer: it is then left running until the next start of Berth, which takes 60 s longer ([As a service on macOS](docs/configuration.md#as-a-service-on-macos)) |
| Every other host config | Nothing. The engines for speech and transcription are only there when you add them |

From a build before `1.0.0rc2`, see also "Coming from an earlier build" in the section of [1.0.0rc2](#100rc2-2026-12-29).

### Before you go back to 1.0.0rc2

Follow [Go back](docs/configuration.md#go-back). A Berth that uses nothing of what is new here can go back as it is. Otherwise do this, the parts in the web UI while `1.0.0rc3` still runs:

- **Workloads and model defaults with `task: speech` or `task: transcription`**: delete them. `1.0.0rc2` does not start with one.
- **A program of type `crispasr`** in `programs` of the host config: take it out. `1.0.0rc2` does not start with it.
- **An engine of type `crispasr`, or one with `tasks: [speech]` or `tasks: [transcription]`**: remove it on the Engines page. `1.0.0rc2` starts with one, but names it as a problem and does not use it. The folder `crispasr-home` in `data_dir` can be deleted.
- **`prompt_cache: off` for a model or workload on an engine other than Splash**: take it out. In `1.0.0rc2` it makes the name unavailable.
- **OpenID Connect in the host config**: take `client_secret_file` out. `1.0.0rc2` goes by what is set in the web UI and ignores the provider in the host config, so sign in there with the admin key and set the provider on the Settings page and the client secret on the Keys page.

### Not checked with a real engine

The built package of this candidate was installed alone on macOS 27.2.1 on 2026-12-31. It started with the settings of a `1.0.0rc2`, and that went back to its files. What follows is new and has only been checked with the stand-ins of the tests, or only in part. The list of [1.0.0rc2](#100rc2-2026-12-29) still holds for the rest.

- **Speech and transcription on `mlx-serve`** have run with 26.12.6 on macOS, with Kokoro and Qwen3-ASR, and take more memory than the example host config of `1.0.0rc3` reserves: [what it has to be](docs/configuration.md#an-mlx-serve-engine-for-speech). Not checked there: other models, and a client that leaves. On CrispASR 0.8.61 and oMLX 0.8.9 both have run too, with a recording of up to 4 minutes.
- **Token counts and rates on the Usage and State pages** are right with a real `llama-server` and `mlx-serve` 26.12.6. Not checked with oMLX, Basalt or Splash.
- **A model folder that Basalt cannot load** failed after 0.5 s and left no process, with Basalt 0.24.0. Not tried with 0.25.0, which the support profile is made from.
- **An oMLX that is short of memory**: the notice at `soft` and at `hard`.
- **The GPU limit of macOS**: the warning about a limit above 95 % of the memory, and that a change shows without a restart. Berth reads the limit right, and `berth check` warned about a budget above it.
- **Memory after an engine was killed on macOS**: all of it came back, in one run each with 2 GB on `llama-server` and 22 GB on `mlx-serve`. Not tried with a larger model.
- **`context_length` from a real ModelHarbor**: the two have not run together with it.
- **Generated keys in Safari and Firefox.** They were tried in Chromium. The web UI as a whole has not been opened in Safari.

## 1.0.0rc2 (2026-12-29)

The candidate for 1.0, the first release, and the first version with a tag. It runs in a pilot with one real client first, and 1.0.0 follows when that has passed.

New since the last build that says `1.0.0rc1`, which never had a tag:

- **MP4 files for Open WebUI**, with the optional program `berth videos`.
- **An engine gets 60 s to stop on macOS** before Berth kills it. A launchd service needs a change for it: see "Coming from an earlier build".
- **`drafting` is on by itself on Splash**, and Mistral 5 Nano is among its model families.
- Just after a model is unloaded, a late count of the free memory no longer costs a second idle model.

The rest of this section is all that 1.0 does.

Berth is for one host that runs local models. Clients ask for a model by name on one address. Berth loads it, holds the request until it can be answered, and keeps the loaded models inside a memory budget.

### Serve models by name

- **One OpenAI-compatible address** for chat, completions, responses, embeddings, rerank and images, and a video endpoint of `mlx-serve` ([docs/http-api.md](docs/http-api.md)). A request for a model that is not loaded waits up to 120 s, or as long as you set, and then gets a `503` with the reason.
- **Splash** for chat, for the few model families it runs, each with its DFlash2 draft: add an engine of type `splash` ([The Splash support profile](docs/configuration.md#the-splash-support-profile)). Nothing has to change in a config without one. `drafting` is on by itself there, and `false` is refused. The families are those of Splash 1.9.3, which adds Mistral 5 Nano. Splash may read parts of a model from the SSD, so a `memory_gb` below the size of the files runs a model in less memory. Only the Qwen4-35B-A3B family has run.
- **Splash keeps its prompt cache on disk, on by default**, so the next turn of a long conversation need not read its whole prompt again after an unload or restart. **With Splash 1.9.2 this stores prompts and replies unencrypted**, and 1.9.3 says it encrypts them, with a key that is in `data_dir` too. They are in `splash-prompt-cache` in `data_dir`, up to 32 GiB for each running instance. Turn it off with `prompt_cache: off` on the engine, or keep it only while a model is loaded with `session` ([The prompt cache of Splash](docs/configuration.md#the-prompt-cache-of-splash)).
- **Video with sound on `mlx-serve`**, for example with LTX-2.5: add a second `mlx-serve` engine with `tasks: [video]` ([An `mlx-serve` engine for video](docs/configuration.md#an-mlx-serve-engine-for-video)). Nothing has to change in a config without one. The answer is raw pictures and sound, and not an MP4. A long video in HD needs far more memory than Berth estimates, so give the model a `memory_gb`.
- **MP4 files for Open WebUI**, or another client that wants OpenAI's `/v1/videos`: `berth videos` is an optional program beside Berth, with a settings file of its own ([docs/videos.md](docs/videos.md)). It needs `ffmpeg`. Finished videos are files in its folder for an hour, or as long as you set. Nothing changes for a Berth without it. It has run with a real engine on macOS, but not with a whole Open WebUI yet.
- **Engines side by side.** Berth starts and stops `llama-server` for GGUF models and `mlx-serve` or [Basalt](https://github.com/goodmai/basalt) (chat only) for MLX models, one process for each loaded model. It attaches to an oMLX that your service manager keeps running, and loads and unloads models inside it. Splash runs one process for each model too. Each process of `mlx-serve`, Basalt and Splash has a random key, so another program on the host cannot use it past Berth.
- **Workloads**: stable names for clients. Point one at another model, engine or profile, and no client has to change. A model can also be asked for by its alias.
- **Engine profiles**: context length, requests in parallel, idle unload time and more, for a workload or as a model's default. `options` gives an engine those of its own options that Berth offers for it.
- **Names that need the same load share it.** On oMLX that includes names that differ only in request settings, such as `temperature`.
- **Draft models** on `llama-server`, `mlx-serve`, oMLX and Splash. When the engine does not use the draft, the load fails with the reason and is not served without it.

### Keep the host inside its memory

- One memory budget for all engines. oMLX has a fixed part of it, or shares it up to a maximum.
- When room is needed, the idle model that was used longest ago goes first. A busy one gets no new requests after 30 s and goes when its answers are done. **A resident model and one with a request in flight are never unloaded for room.**
- An idle model is unloaded after 15 minutes, or as you set it for the workload.
- With `memory.keep_free_gb`, a load also waits while the host itself has too little free memory, whatever the budget says. Just after a model is unloaded, Berth gives the system 2 s to count its memory as free before it unloads another one.
- On a Mac, Berth warns when the budget is above what the GPU may use.
- On a Mac, an engine gets 60 s to stop before Berth kills it. When its memory does not come back after a kill, the log and the State page say so ([Do not kill an engine on macOS](docs/configuration.md#do-not-kill-an-engine-on-macos)).

### See and control it

- **A web UI** and a management API, both with the admin key: edit models and workloads while Berth runs, load, unload and reload a model, stop a running request, and export and import everything for a backup. Each page shows Berth's version.
- **Settings** on a page of their own: the memory budget, the free memory to keep, the hold limit, the wait before draining, the log level, where the models come from, the model folders, the default engines, the catalog's addresses, how long usage totals are kept, and the address, public URL, trusted proxies and web UI of Berth itself. A change counts without a restart, but for the source of the models and the usage totals. The first start takes them over from the host config ([Settings that Berth keeps](docs/configuration.md#settings-that-berth-keeps)).
- **No lockout.** A change of how Berth is reached is undone after 5 minutes unless somebody signs in with it. On the host, `berth settings` shows the settings and can put the former ones back ([When nobody can reach Berth](docs/configuration.md#when-nobody-can-reach-berth)).
- **Set up in the browser.** A new Berth needs only its data folder, the admin key and the programs of its engines in the host config. It listens on the host alone until you give it another address ([Set up a new Berth](docs/configuration.md#set-up-a-new-berth)).
- **Sign in with OpenID Connect**, if you want: people in one group of your provider, such as Keycloak, can use the web UI without the admin key. That key goes on working ([Signing in with OpenID Connect](docs/configuration.md#signing-in-with-openid-connect)). Not tried with Authentik yet.
- **Engines** on a page of their own: add, change and remove them while Berth runs. A change counts for new loads, and ends no request. An engine is started with one of the programs that the host config names: the page offers their names, and never shows or takes a path. The first start takes the engines over from the host config ([Engines](docs/configuration.md#engines)).
- **Custom options**: a file on the host can give an engine, model or workload options that Berth does not offer. **Berth does not support them** ([Custom options](docs/configuration.md#custom-options)).
- **Keys** on a page of their own: the inference keys with the names of their clients, the catalog's token and oMLX's keys can be set, replaced and removed, at once and without a restart. Berth never shows a key again, and no export has one. The first start takes them over from the key files. The admin key stays in its file ([Keys that Berth keeps](docs/configuration.md#keys-that-berth-keeps)).
- **A shorter model list**: two settings leave models without a workload, or names that cannot be served, out of what clients see in `/v1/models`. A hidden name still answers ([The model list](docs/configuration.md#the-model-list)).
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

Builds from before 2026-12-27 say version `0.0.1`, and those from then on `1.0.0rc1`, so go by the date of the commit. **Each `llama-server` and `mlx-serve` engine needs a change.** A host config with `omlx` engines only that a build from 2026-12-26 accepts needs none. Workloads and model defaults can need one.

| Your build is from | It concerns | What to do |
|---|---|---|
| 2026-12-28 or earlier | With the catalog: `catalog.inventory_cache` | Nothing. The first start copies that file to `inventory.json` in `data_dir`, and the setting is not used after that. Then take it out, and delete the old file. A build from before needs the setting again |
| 2026-12-27 or earlier | Each `mlx-serve` engine | **Required: Berth does not start without it.** Replace `command` by `program`, the path alone, and `options` with what else the command set ([The `mlx-serve` support profile](docs/configuration.md#the-mlx-serve-support-profile)). Options that Berth does not offer, such as `--timeout`, `--max-concurrent` and `--gpu-ceiling-gib`, are left out. A path with a space needs quotes of its own. Models and workloads with an option that is not in the list are unavailable: `berth check` names them |
| 2026-12-27 or earlier | Each `llama-server` engine | **Required: Berth does not start without it.** Replace `command` by `program`, the path alone, and `options` with what else the command set, without `--host`, `--port`, `--model`, `--alias`, `--fit off`, `--ctx-size` and `--parallel`, which Berth gives ([The `llama-server` support profile](docs/configuration.md#the-llama-server-support-profile)). Flags for what is on already (`--jinja`, `--cache-prompt`, `--slots`) are left out, and `--metrics` too. `--no-webui` stays, as an option. `-ngl` or `--n-gpu-layers` becomes the profile setting `gpu_layers` of each model default or workload that needs it, with `gpu_layers` in the engine's `settings`: there is no value for the whole engine. `mlock` or `no-mmap` becomes the option `load-mode`, which an older `llama-server` does not have: check yours first. A path with a space needs quotes of its own |
| 2026-12-28 or earlier | `memory`, `hold_s`, `drain_after_s` and `log_level` in the host config | Nothing has to be done. The first start takes them over into `settings.json` in `data_dir`, and from then on a change in the host config has no effect: use the Settings page. A script that sets them in the host config has to use `PUT settings` instead. Add `settings.json` to your backup |
| 2026-12-28 or earlier | `engines` in the host config | Nothing has to be done. The first start takes them over into `settings.json`, and from then on only the program of each counts there: use the Engines page. Before you take an engine out of the host config, give its program in [`programs`](docs/configuration.md#programs). A build from before needs the engines in the host config, and refuses `programs` and `custom_options_file` |
| 2026-12-28 or earlier | `listen`, `public_url`, `trusted_proxies`, `ui` and `usage_keep_days` in the host config | Nothing has to be done. The first start takes them over into `settings.json`, and from then on a change in the host config has no effect: use the Settings page, or `berth settings` on the host when no page can be opened |
| 2026-12-28 or earlier | `keys.inference_file`, `catalog.token_file`, and `admin_key_file` or `admin_key_env` of an oMLX | Nothing has to be done. The first start takes the keys over into `keys.json` in `data_dir`. **From then on a key that is taken out of its file still works: remove it on the Keys page.** A script that writes these files has to use the [management API](docs/http-api.md#keys) instead. Then take the settings out of the host config and delete the files, but not `keys.admin_file`. Before you go back to such a build, bring the files up to date ([Go back](docs/configuration.md#go-back)) |
| 2026-12-29 or earlier, also `1.0.0rc1` | A launchd service | Set `ExitTimeOut` to at least 60. The example has 150, but macOS 26.4 and later give 60 s at most ([As a service on macOS](docs/configuration.md#as-a-service-on-macos)) |
| 2026-12-28 or earlier | A `splash` engine | It now keeps prompts and replies on disk, unencrypted. Give the engine `prompt_cache: off` if it must not. Allow systemd more than 60 s to stop Berth, as the example now does with 90 |
| 2026-12-27 or earlier | A model or workload with options for `llama-server` | An option that is not in the list, also `cache-disk`, `log-prompts-dir`, `slot-save-path` and `lora`, makes it unavailable, and so does a number written as text, one above the option's maximum, or `cpu-moe` together with `n-cpu-moe`: `berth check` names them |
| 2026-12-23 or earlier | Each `llama-server` engine | Berth adds `cache-ram`, 2048 MiB when left out, to the size of each chat load: check that your models still fit the budget ([The prompt cache of `llama-server`](docs/configuration.md#the-prompt-cache-of-llama-server)) |
| 2026-12-27 or earlier | Workloads and model defaults that give oMLX `options` | Only the settings in [Berth's list](docs/configuration.md#engine-options-on-omlx) can be given, with values of the right kind. Others, such as `lora-adapter`, make the name unavailable: `berth check` names them. Take them out. What Berth had written into oMLX for them is put back at the next load of the model |
| 2026-12-23 or earlier | With the catalog: models for which nothing in Berth names an engine | Berth now follows the engine type that was set to Allowed in the catalog, before `default_engine`. A model that the catalog lists only for engine types Berth cannot run is unavailable. To decide it yourself, name the engine in the workload or the model default |
| 2026-12-24 or earlier | The same models | Berth no longer takes an engine or a draft of a type that was set to Denied in the catalog. Name it in Berth if you want it all the same |
| 2026-12-24 or earlier | An `mlx-serve` engine without `tasks` | It is now for embeddings too. With the catalog, a model for embeddings moves to it from `default_engine` when `mlx-serve` was set to Allowed for the model there. `tasks: [chat]` keeps it as it was |
| 2026-12-24 or earlier | A systemd service copied from the example | Add `LimitCORE=1`. Without it, a crash can leave Berth's memory on the disk, with keys and requests in it |
| 2026-12-25 or earlier | An `mlx-serve` engine with the numbers of the example | They are measured now: `overhead_factor: 1.1` and `overhead_gb: 5`, in place of 1.2 and 4, which were too low for one of the models that were measured |
| 2026-12-25 or earlier | `llama-server` behind the LLM gateway | Give the engine the option `sse-ping-interval: 10`. Otherwise the gateway can end a stream while a long prompt is read |
| 2026-12-26 or earlier | A script that reads the log | Lines about a request to a model now have `from client <name>` after the model |
| 2026-12-26 or earlier | An inference key that begins with `client=` | Replace it: Berth does not start with it |

### Before you go back to an earlier build

Follow [Go back](docs/configuration.md#go-back). What an earlier build does with what this one leaves:

- **The settings on the Settings page**: an earlier build does not know `settings.json` and goes by the host config, so write your values there. `listen`, `memory.budget_gb`, `models` and `engines` are required in it. The file can stay. If you change settings while you are back, delete it before you update again, and they are taken over anew.
- **`llama-server` and `mlx-serve` engines**: an earlier build needs `command` and does not start with `program`. Put back the host config that you kept for that build.
- **A Splash engine**: an earlier build does not start with `type: splash`. Take the engine out of the host config, and name another engine where models or workloads name it. A build that has Splash but not its prompt cache does not start with the settings `prompt_cache…` or with `prompt_cache` in an engine's `settings`, and refuses entries that give it. It leaves `splash-prompt-cache` in `data_dir`: delete the folder. A build from before `drafting` was on by itself wants `drafting` in the engine's `settings` and `drafting: true` for each name.
- **Client names**: a build from 2026-12-26 or earlier does not start while `inference_file` has any, and its `berth check` does not say so. Take the names out first.
- **A Basalt engine**: an earlier build does not start with `type: basalt`. Take the engine out of the host config, and name another engine where models or workloads name it.
- **An engine for video**: an earlier build does not start with `tasks: [video]`, and refuses entries with `task: video`. Take the engine and those entries out.
- **Settings it does not know**: it does not start, and its `berth check` names them. Take `model_list`, `usage_keep_days` and `openid_connect` out of the host config if they are there. For a build from 2026-12-24 or earlier these can also be `log_level`, `memory.keep_free_gb`, `memory_max_gb`, `tasks` and `options`.
- **Signing in with OpenID Connect**: only the admin key signs in to an earlier build. One from 2026-12-28 that already has `settings.json` or `keys.json` cannot use them with `openid_connect` in them. Before you go back to it, stop Berth and take `openid_connect` out of both files, also where it is `null`.
- **Usage totals**: `usage.sqlite3` stays where it is, and nothing is counted meanwhile.
- **oMLX**: profiles named `berth-…` can stay in oMLX, because a build from 2026-12-26 or earlier does not know them. They do no harm, and you can delete them on oMLX's page. A build that does not know `options` does not put back the settings that Berth has saved there for a model.

### Not checked with a real engine

Berth has run on macOS with `llama-server` 1.2.0 (build 13368), `mlx-serve` 26.12.6, oMLX 0.8.9, Splash 1.9.2 and Basalt 0.25.0, also beside each other and, but for the last two, with ModelHarbor, and on Windows and Linux with `llama-server`. **What follows is in this release, but has only been checked with the stand-ins of the tests.** The details are in [docs/plan.md](docs/plan.md), "Unverified".

- **Splash** with a model family other than Qwen4-35B-A3B, two of its models loaded at once, and Splash 1.9.3.
- **What each engine option does to an answer.** Each was given to its real engine on macOS, and the load answered.
- **Basalt** with a large model. A prompt of 500,000 tokens took 8 GB more than Berth had reserved for a small one, and Basalt keeps running when Berth is killed, until Berth starts again.
- **Images on `mlx-serve`** have run with two models, making and changing pictures. Not known is the most memory a picture takes (the `overhead_gb` in the example is a guess), and the largest sizes and models of a catalog have not run ([issue 69](https://github.com/cmacnichol/Berth/issues/69), [issue 73](https://github.com/cmacnichol/Berth/issues/73)).
- **Video on `mlx-serve`** has run with one model, the 8-bit LTX-2.5, registered in Berth. Not tried: other models, one of a catalog, and a request through a reverse proxy or an LLM gateway.
- **The recent events over a longer time**, and what oMLX leaves in them while it is only busy ([issue 147](https://github.com/cmacnichol/Berth/issues/147)).
- **The State page beside real engines**: the running requests with their last output, and the time until an idle model is unloaded. The values it shows were right.
- **The warning about the GPU limit on the State page.** Berth has read the right limit on a Mac, and `berth check` has warned there. Whether the limit counts for all programs together or for each by itself is not known.
- **Client names.**
- **Some drafts**: MTP, DFlash and Eagle3 drafts on `llama-server`, and on `mlx-serve` DFlash drafts and any draft for a mixture-of-experts model.
- **Rerank on oMLX.** With `llama-server`, rerank and inputs over 2048 tokens have run on Windows, and not on macOS or Linux.
- **A request during an update of its model**, with a real ModelHarbor. Berth holds it when ModelHarbor is from 2026-12-26 or later. When two workloads use the model with other load settings, Berth can unload the older revision for the second one. ModelHarbor supports that since its `1.0.0rc2` ([its issue 368](https://github.com/cmacnichol/ModelHarbor/issues/368)), and the two have not run together with it.

Not tried either: on macOS a start at boot, the steps that install the package as a service, and the web UI in Safari itself. On any system, signing in through a real reverse proxy with HTTPS.

### Known limits

- **A load's size is an estimate from its files.** A long context and long prompts in parallel can take more than Berth reserves. On `llama-server`, embeddings and rerank with a long context take many times the size of a small model. Give such a model a `memory_gb`. The State page shows what each load really takes.
- On macOS, the free memory that the system reports can stay too low after a `llama-server` has ended: 4.4 GB too low, 4 minutes after a model of 35 GB was unloaded. `memory.keep_free_gb` then holds loads back without need.
- **oMLX writes requests to `/v1/responses` and their answers to disk by default**, and has no setting against it ([What engines keep of requests](docs/configuration.md#what-engines-keep-of-requests)).
- Through an LLM gateway, `Retry-After` and Berth's reason for a `503` may not reach the client. The one that was tried drops both. On a route with a fallback it asks that after any error, also when you have stopped the request in Berth.
- Basalt has no `/v1/completions`; Berth refuses it for a model on Basalt.
- Anthropic's Messages API is not supported, there are no metrics for Prometheus, and a workload has no second model to fall back to.
- Windows is for development and tests. Berth is not supported as a Windows service.
- The web UI has not been tried with a screen reader.

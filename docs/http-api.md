# HTTP API

What Berth answers on its `listen` address. The reasons are in [design.md](design.md), "How Berth answers". The hooks the catalog calls are on an address of their own, `hooks_listen`, with their own token and none of the paths below ([hook-contract.md](hook-contract.md)).

Every request needs `Authorization: Bearer <key>`, or for the management API a browser session (see "Browser sessions"). There are two kinds of key, and neither opens the other's part ([configuration.md](configuration.md), "Keys that Berth keeps" and "Key files").

## With an inference key

| Endpoint | For a model with `task` |
|---|---|
| `POST /v1/chat/completions` | `chat` |
| `POST /v1/completions` | `chat` |
| `POST /v1/responses` | `chat` |
| `POST /v1/embeddings` | `embeddings` |
| `POST /v1/rerank` | `rerank` |
| `POST /v1/images/generations` | `images` |
| `POST /v1/images/edits` | `images` |
| `POST /v1/video/generations` | `video` |
| `POST /v1/audio/speech` | `speech` |
| `POST /v1/audio/transcriptions` | `transcription` |
| `GET /v1/models` | |

The `model` field names a workload or an alias. Berth replaces it with the name the engine knows and passes the rest of the request on as it is. No status is sent before the engine answers.

In the answer, `model` is the name from the request again, whatever the engine put there: at the top level, and directly inside `response` as in the events of `/v1/responses`. An answer without the field gets none, and everything else stays as the engine sent it. An answer that is not JSON, such as a sound, or that the engine compressed although Berth asks it not to, is passed on unchanged. `Content-Length` is left out when the length is not known in time.

While the host is reserved, only requests with the header `X-Berth-Reservation` and the id of that reservation are taken: "[Reserving the host](#reserving-the-host)". The header does not reach the engine. At any other time it means nothing.

Every answer from an engine, an error too, has the header `Berth-Alias` with the alias of the load that answered, also when the request named that alias. Berth's own errors do not have it. A character outside visible ASCII, and `%`, would be percent-encoded; the aliases Berth accepts have none.

`/v1/models` is the OpenAI list with every workload and alias, except those that the operator hides ([configuration.md](configuration.md#the-model-list)). A hidden name still answers. Each entry has four fields more.

`max_model_len` is the context length of that name: the tokens for one request, prompt and answer together, whatever the number of requests in parallel. For embeddings on `mlx-serve` it is for one input ([configuration.md](configuration.md), "The `mlx-serve` support profile"). It is what the name's engine profile asks for, else the supported length or the engine's default ([configuration.md](configuration.md), "The context length"). While the model is loaded and its engine gives less, it is that lower number. It is `null` when `ready` is `false`, for images, video, speech and transcription, and for a model on oMLX, whose context length Berth does not set.

`context_length` is always the same as `max_model_len`, and `architecture` is an object with `output_modalities`, a list of what the name answers with. They have the names and shape of OpenRouter's model list, for clients that find their models with it:

| Name | `output_modalities` |
|---|---|
| `chat` | `["text"]` |
| `embeddings` | `["embeddings"]` |
| `rerank` | `["rerank"]` |
| `images` | `["image"]` |
| `video` | `["video"]` |
| `speech` | `["speech"]` |
| `transcription` | `["transcription"]` |
| Any whose `ready` is `false` | `[]` |

Berth gives none of the other fields of that list, such as `supported_parameters`, because it does not know them. OpenCode 2.x, for example, finds the chat models by itself with this provider in its configuration:

```json
{
  "providers": {
    "berth": {
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": { "baseURL": "http://berth.example.lan:8080/v1", "apiKey": "{env:BERTH_API_KEY}" },
      "discovery": { "format": "openrouter" }
    }
  }
}
```

OpenCode takes a context length of `null` for 200,000 tokens. Set the limit of such a model there by hand.

Berth goes by the task of the name's engine profile, and that is `chat` when none is set. So the alias of a model for embeddings, images or speech is listed as one for chat until its model default says otherwise. `model_list.hide_without_workload` leaves all aliases out ([configuration.md](configuration.md#the-model-list)).

`berth` is an object:

| Field | Value |
|---|---|
| `kind` | `workload` or `alias` |
| `task` | `chat`, `embeddings`, `rerank`, `images`, `video`, `speech` or `transcription`; `null` when the name cannot be served |
| `ready` | Whether the name can be served. When it is `false`, a request gets the reason |
| `load` | `unloaded`, `preparing` (the catalog makes its files ready), `waiting` (for room in memory), `loading`, `loaded`, `unknown` or `unloading`. `unknown` means that Berth had loaded the model in an engine that it cannot use now, so it cannot tell whether the model is still in memory. Requests wait up to the hold limit |

### Continuing a response

A request to `/v1/responses` can continue an earlier answer by naming its `id` in `previous_response_id`. For that the engine has to keep the earlier request and its answer. **It does so unless that request has `store: false`**, on oMLX as text on disk ([configuration.md](configuration.md#what-engines-keep-of-requests)). With `store: false`, send the whole conversation in each request instead.

| Engine | `previous_response_id` |
|---|---|
| oMLX | Works for the last 1,000 answers, also after an unload or a restart |
| `mlx-serve` | Works for the last 256, until the model is unloaded |
| `llama-server` | Refused by the engine. It keeps nothing, whatever `store` says |
| Basalt | Not found in its source (0.25.0): assume it does not work |

An `id` that the engine does not have gets its `404`. Berth has no endpoint to read or delete a kept answer. All of this was read in the engines' source, and not run through Berth.

### Images

Berth passes requests and answers on, so what a request may ask is up to the engine. `mlx-serve` makes images. The table is what the source of `mlx-serve` says (26.12.6). Making, editing and streaming a picture have run; the rest was not seen in a run.

| | OpenAI | `mlx-serve` |
|---|---|---|
| The picture | A link or base64 | One PNG as base64, in `data[0].b64_json`. No `usage`, and `created` is `0` |
| `n`, `response_format`, `output_format` for generating | Followed | Ignored |
| `size` | Followed | Width and height, such as `1024x1024`. **The engine changes a size that the model cannot make, without an error**: see below |
| `stream: true` for generating | Events such as `image_generation.partial_image` | Events of its own with the `type` `progress`, `complete` or `error`. With `preview: true` as well, the `progress` of each step has a small JPEG as base64 in `preview`. FLUX.2 and Qwen-Image can do that, not every model |
| Changing a picture | The edits endpoint | That, or JSON on the generations endpoint with `mode: "edit"`, the picture as base64 in `image` and more of them in `ref_images`. The model has to be able to |
| A new picture that starts from another one | Not on its generations endpoint | JSON on the generations endpoint with `mode: "variation"` and the picture in `image`. `strength`, above 0 and up to 1, says how far the new one may go from it, and is 0.6 when left out. **An `image` without a `mode` means this too, and not an edit** |
| `mask`, `stream`, `n` above 1, `response_format: url`, or another `output_format` than `png` in an edit form | Followed | `400` from the engine |
| Settings of its own | | Such as `steps`, `seed`, `guidance_scale` and `negative_prompt` |

**The size of a picture.** Each side is moved into what the model can make, 256 to 1536 for FLUX.2 klein and up to 2048 for Qwen-Image-2.1, and rounded to a multiple of 16 or 32. The answer does not say so: only the picture shows its real size. Without a `size`, or with one that the engine cannot read, such as `auto`, a picture is 1024x1024, and an edit takes its shape from a picture it was given.

**The edits endpoint takes a multipart form only**, as OpenAI's does. Berth reads the part `model`, replaces its value and passes on every other byte. It takes forms as the usual clients write them, and refuses any that the engine might read differently, for example with text before the first part.

**Berth refuses requests that name adapter files**, because the engine would open any file on the host that a client names. In JSON these are `lora_path` and `lora_paths`, at any depth; in a form also `lora_scale` and `lora_scales`. A prompt may contain the words.

### Video

`mlx-serve` makes video. This is its own endpoint and not OpenAI's: there is no job to ask about later, no `/v1/videos` and no MP4. A client that needs those asks [the converter](videos.md). Berth passes the request on, `model` aside, and the answer as it comes. The facts are of LTX-2.5 on `mlx-serve` 26.12.6.

| | |
|---|---|
| Request | JSON with `model` and `prompt`. **Give `width`, `height` and `num_frames` too**: without them a video is 384x256 with 9 frames, a third of a second. It always has 24 frames a second |
| More fields | `seed`, `first_frame_image` and `last_frame_image` (base64), `decoder` (`conv` or `diffusion`), `pipeline` (`one_stage`, `two_stage`, `two_stage_hq`), `audio` and others. `steps` does nothing with `one_stage`: LTX-2.5 then always takes 8 |
| Changed without an error | Each side is rounded down to a multiple of 32, and the number of frames to a multiple of 8 plus 1. A `first_frame_image` that cannot be read is left out *(read in the source)* |
| Refused with `400` | No `prompt`, more than 768 MiB of raw pictures, and for the two-stage pipelines a side that 64 does not divide |
| Answer | One JSON object, with `frames`, `width`, `height`, `fps`, the pictures as base64 of raw RGB in `data` (`format: rgb8`), and the sound in `audio_data` as 16-bit PCM with its `audio_sample_rate` and `audio_channels`. **The client makes the file**, for example with `ffmpeg` |
| `stream: true` | Events with the `type` `progress`, `complete` (the whole answer, in one event) or `error` |

**The answer is large**: 153 MB for 4 seconds at 768x512, and up to about 1.1 GB. Berth does not hold it in memory.

On a Mac with an M5 Max and 128 GB, with the 8-bit model loaded:

| Video | Time | Most memory | Answer |
|---|---|---|---|
| 768x512, 1 second | 13 s | 43 GB | 39 MB |
| 768x512, 4 seconds | 39 s | 48 GB | 153 MB |
| 1280x704, 4 seconds | 95 s | 62 GB | 350 MB |
| 1920x1088, 2 seconds | 122 s | 65 GB | 410 MB |
| 1280x704, 10 seconds | 325 s | 96 GB | 870 MB |

A client that leaves ends the work within seconds, and its place in Berth is free at once. Requests that name adapter files are refused as for images.

### Speech

`POST /v1/audio/speech` turns text into sound, with a model on `mlx-serve`, oMLX or CrispASR. Berth passes the request on, `model` aside, and the answer as it comes. It converts nothing: which voices and formats there are is up to the engine and its model, and what the engine refuses goes to the client as the engine says it. **`mlx-serve` 26.12.6, oMLX 0.8.9 and CrispASR 0.8.61 have run behind Berth on macOS (2026-12-31).** On `mlx-serve` that was Kokoro, as WAV, as PCM and as a stream, with and without a voice. The other facts were read in the source of `mlx-serve` 26.12.6 and oMLX 0.8.9.

| | OpenAI | `mlx-serve` | oMLX |
|---|---|---|---|
| `voice` | Required, a name of OpenAI's | A name of the model's own, such as `af_heart` for Kokoro. Some models need none | The same |
| A voice to copy | Not in the request | `ref_audio`, a WAV as base64, with Qwen3-TTS and Ming-3.0-tts. `ref_text`, what is said in it, counts for Ming only | `ref_audio` as base64, up to 20 MB, and `ref_text`, for models that can |
| How to speak | `instructions` | `instructions` for some Qwen3-TTS models, `instruction` for Ming | `instructions`, for models that can |
| `response_format` | `mp3` when left out | **WAV, whatever is asked for.** With `pcm`, the samples without a header. Ming refuses all but `wav` | `wav` when left out, `mp3`, `opus`, `flac` or `pcm`. Others are refused |
| `stream: true` | Not a field of this endpoint | Events with the `type` `progress`, `complete` or `error`. **The whole sound comes as base64 WAV in `data` of `complete`**, so a stream shows progress and is not heard earlier. Not with `pcm` | One WAV that comes in pieces, as `audio/wav` and without events. A client can play it while it comes. Only with `wav` |
| `stream_format` | `audio` or `sse` | Not read: use `stream` | Not read: use `stream` |

**Slow speech takes more memory on `mlx-serve`** than the example host config reserves. What the operator has to do for a `speed` below 1 is in [configuration.md](configuration.md#an-mlx-serve-engine-for-speech).

The `Content-Type` is the engine's: `audio/wav`, `audio/pcm` and, from oMLX, `audio/mpeg`, `audio/ogg` or `audio/flac`. **A client that expects MP3 without asking gets WAV.**

An error after a stream has begun is an event with the `type` `error` on `mlx-serve`. On oMLX the connection is cut, and so is the client's.

When a client leaves, its place is free at once on `mlx-serve`. On oMLX it stays taken until oMLX has finished the sound, or with `stream: true` the piece it is making.

**CrispASR** answers in `wav` when the request names no format, or in `mp3`, `aac`, `opus`, `pcm` or `f32`, and refuses others with `400`. `voice` is a name of the model's own, or of a file in Berth's [voice folder](configuration.md#voices-of-crispasr), without a path and without its ending. Berth refuses any other with `400`, and a file there that is a link to somewhere else. A copied voice needs `consent_attestation` in the request. Berth passes it on and never adds it. With `stream: true` the sound comes in pieces as `audio/pcm`, without a header, so a client can play it early. A field that is there with the value `null` can fail with `500`. The place of a client that left stays taken until the sound is complete, or until the stream ends.

Requests that name adapter files are refused as for images. Berth has no list of voices, `GET /v1/audio/voices`.

### Transcription

A recording goes in as OpenAI's multipart form, and its text comes back. Berth replaces the value of the part `model` and passes on every other byte. It takes the forms that `curl` and the `openai` client write, and refuses any that can be read in more than one way, and any that names adapter files, as for a picture. **`mlx-serve` 26.12.6, oMLX 0.8.9 and CrispASR 0.8.61 have run behind Berth on macOS (2026-12-31).** On `mlx-serve` that was Qwen3-ASR, with `json`, `text` and `verbose_json`. The table is what the source says of `mlx-serve` 26.12.6 and oMLX 0.8.9.

| | `mlx-serve` | oMLX |
|---|---|---|
| Recordings | WAV only: PCM with 16 or 24 bits, or 32-bit float. Any other gets `400` | WAV, MP3, FLAC and others, some only with `ffmpeg` on the host |
| Largest | 128 MB for the whole request, which is Berth's own limit | 100 MB, a setting of oMLX |
| `response_format: json` | `{"text": ...}` | `text`, with `language`, `duration` and `segments` |
| `verbose_json` | Yes. With Qwen3-ASR one segment for up to 20 minutes, without the times of words | The same as `json` |
| `text` | Plain text | **Ignored: the answer is JSON** |
| `srt`, `vtt` | Plain text, with a model that knows the times by itself, such as Nemotron. `400` with Qwen3-ASR | **Ignored: the answer is JSON** |
| `diarized_json` (who speaks) | `400` with Qwen3-ASR | With VibeVoice and Nemotron |
| `stream: true` | `400` | Events `transcript.text.delta`, then `transcript.text.done`. No `[DONE]` |
| `temperature` | 0 to 1 | Ignored |
| `prompt`, `language` | Yes. Nemotron takes one of the two, LFM3-Audio no `prompt` | Passed to the model |

- **Turn other recordings into WAV before you send them to `mlx-serve`**, for example with `ffmpeg -i talk.m4a -ar 16000 -ac 1 talk.wav`. Such a file takes about 115 MB an hour.
- An answer in plain text reaches the client as the engine sent it. Neither engine puts a model's name into an answer.
- One recording is worked on at a time, and others wait in Berth. An answer that is not streamed sends nothing until it is complete, so a client or proxy needs a time limit longer than the work takes.
- When the client leaves, the place stays taken until the engine says that it is done. A stream that has sent text frees it at once.
- **CrispASR** takes WAV, MP3, FLAC and M4A, and gives `json`, `verbose_json`, `text`, `srt`, `vtt` and `diarized_json`. With `stream: true` a model that cannot stream answers in one piece. `vad`, `diarize` and punctuation can need a [helper model](configuration.md#helper-models-of-crispasr), which the engine downloads at the first such request. `diarize=true` labels who speaks in `srt`, `vtt` and `diarized_json`; `diarize_method=foxnose` also needs `diarize_embedder=auto`.
- `/v1/audio/translations` and transcribing while somebody speaks (`/v1/realtime`) are not there.

## With the admin key: the management API

All of it is under `/api/v1/`. Paths of registered model files appear here and nowhere else, those of the catalog's nowhere; engine commands, engine addresses, keys and key file paths appear nowhere.

| Endpoint | What it does |
|---|---|
| `GET host` | The host name, `api_version` (`1`), Berth's version, the model source, the default engine for each format, `engine_types`, what each type of engine can be given (its `kind`, `formats`, `tasks`, `settings`, the `profile_settings` a model may be allowed, `support_options` and `support_notes`), and each engine's name, formats, allowed settings, `tasks` it can be used for, context length default and maximum (`max` is `null` when there is none) and `support_options`: for an engine type with a support profile, each option that can be set, with its `name`, `kind` (`flag`, `whole number`, `number`, `choice`, `size`, `true or false`, `text`, `JSON object` or `JSON list`; with `choices`, a `whole number` or `number` takes only those), `choices`, `minimum`, `maximum`, `when_left_out` and `help`, and `null` for any other. An engine type with something to know before choosing it, as `splash`, also has `support_notes`, a text. An engine with the setting `prompt_cache`, as `splash`, has its value in `prompt_cache`. An engine where drafting is on without being asked for, as `splash`, has `drafting`, `true`, which comes before that of `setting_defaults`. `setting_defaults` and `max_parallel` are what a setting gets that no profile states, and the most requests in parallel |
| `GET state` | The memory reserved and measured in each part of the budget, the host's free memory, the workloads, every load with its requests, the names that cannot be served (`rejected`) and those whose last load failed (`failed`), with the reasons, and when it failed (`failed_at`). In `not_loaded`, each model with `keep_loaded` of `when_possible` that has no load now: its `names`, `alias`, `engine`, `size_bytes`, `size_stated` and the `reason`. The last `events`, and `measurements`, `reservation`, `engines` and `catalog`, below. Also the host name, `api_version` and the entries' `version` |
| `POST loads` | Loads a model without a request: [below](#loading-a-model-without-a-request) |
| `POST loads/<id>/unload` | Unloads a load, resident or not. A busy one is drained first: the answer is `202` at once, and `in_flight` in state is what it still waits for |
| `POST loads/<id>/reload` | The same, then loads the model again from the files its alias has by then. The new load has a new `id` |
| `POST loads/<id>/cancel` | Takes back an unload or reload that is still waiting, or a `POST loads` whose load is still `preparing` or `waiting` |
| `POST requests/<id>/stop` | Stops a running request: [below](#stopping-a-running-request) |
| `POST measurements` | Measures how fast a name for chat answers: [below](#measuring-how-fast-a-name-answers) |
| `POST measurements/<id>/cancel` | Ends the measurement that runs |
| `POST reservation` | Reserves the host for one program: [below](#reserving-the-host) |
| `POST reservation/<id>` | Renews that reservation |
| `DELETE reservation/<id>`, `DELETE reservation` | Ends it: the first for the program that has it, the second, whichever there is, for the user |
| `GET usage` | How many requests and tokens there were, by hour, day or month: [below](#usage-totals) |
| `GET requests` | The requests that ended last, each with its token counts and times: [below](#recent-requests) |
| `GET entries` | Every model, model default and workload, and the `version` an edit needs. Looks at the model files again first, so a file that has come back counts from then on |
| `PUT models/<alias>`, `PUT model-defaults/<alias>`, `PUT workloads/<name>` | Creates or replaces one entry. The body is the entry as in [`workloads.json`](configuration.md#models-and-workloads-file) |
| `DELETE` on the same paths | Deletes one entry |
| `GET export` | All entries, in the form of `workloads.json`. This is the backup: [configuration.md](configuration.md), "Backup" |
| `POST import` | Uses such a file **in place of** all entries. What it has that cannot be served is kept, with the reason |
| `GET settings`, `PUT settings` | The settings that Berth keeps itself: [below](#settings) |
| `GET settings/export` | The same settings, in the form of `settings.json`. `409` with `code: settings_unusable` while some of them cannot be used |
| `GET files?folder=<path>` | What one folder inside the model folders holds: name, path, `kind` (`folder`, `file` or `link`) and size. Without `folder`, the model folders. A `link` leads out of the model folders, or to nothing, and is not followed |
| `POST context-length` | What context length an entry would get that is not saved: [below](#the-context-length-of-an-entry). Changes nothing |

For the three on a load: `404` when there is no such load, `409` when it cannot be done now, for example while the model is loading, or a reload while its engine can load nothing. A `cancel` that ends a load answers `200` with the load as it was last; every other success is a `202`. An unload or reload of an `unknown` load is accepted, and carried out once Berth can use the engine again.

A load's `phase` in state has the values of `load` above, except `unloaded`. While it is `unknown`, `waits_for` of its engine, below, says why, and its memory still counts as used. Once Berth can use the engine again, the load is `loaded` if the model is still there. If not, the load is gone, and the model is loaded again for requests that wait, when it is resident, or once there is room when it is [kept loaded when possible](configuration.md#keeping-a-model-loaded).

In state, a load is `outdated` when its alias has moved to other files since it was loaded. It goes on answering, and a reload gives it the new files. Berth never reloads by itself. A file replaced under the same path is not noticed, and a changed link only at the next edit or start.

A load's `keep_loaded` is `no`, `when_possible` or `always`, the strongest of the names that share it. `resident` is `true` only for `always`. `served` of an entry has both for the name alone. In a `profile` that is sent, `resident` with `true` or `false` is still taken for `always` or `no`, but not beside `keep_loaded`; every answer has `keep_loaded` there.

A load's `context_length` is what its profile asks for one request, or `null` where the engine has no such setting. When nobody set one and the engine picks it, it is `null` until the model is loaded, and then what the engine picked. `context_cut_to` is what the engine gives when that is less, else `null`: `llama-server` and `mlx-serve` cut it to the length the model was made for. It is known once the model is loaded; `served` of an entry shows what is asked for. `context_now` is what a request can use in this load, and `null` until that is known. On `llama-server` it can be less than `context_length` because no more memory was free at the start, and the model is loaded again when a request needs more.

A load's `prompt_cache` is its prompt cache on disk, or `null` for an engine without the setting and while there is no process: `setting` (`persistent`, `session` or `off`, as the load was started), `used_bytes` and `limit_bytes` (what it takes and may take now), `persistent` (whether the engine says that it keeps it after it stops) and `off_reason` (why it keeps none although it was asked to, with folders left out). A value that the engine does not give is `null`. `served` of an entry has `prompt_cache` too, the setting alone. With `persistent`, prompts and replies are on the host's disk unencrypted ([configuration.md](configuration.md), "The prompt cache of Splash").

`memory` in state has each part of the budget: one for each oMLX with a pool, with its name as `engine`, and one with `null` for what the pools leave. The loads of an oMLX that shares the budget are in that one.

| Field | Value |
|---|---|
| `capacity_bytes` | How large the part is |
| `used_bytes` | What Berth has **reserved** in it: the sum of `size_bytes` of the loads that are loading, loaded, unknown or unloading. What fits in the budget is decided by this alone. It can be above `capacity_bytes` while running requests take more than was foreseen |
| `measured_bytes` | What is really in memory, or `null` when that is not known. For an oMLX, its whole process with its caches, at the last look. Otherwise the sum over the loads, with the whole process of each oMLX that shares the budget in place of its loads, and `null` when one of them could not be measured |

`memory_maxima` in state lists each oMLX that shares the budget (`memory_max_gb`), and is empty when none does. They are no further parts of the budget:

| Field | Value |
|---|---|
| `engine` | Its name |
| `max_bytes` | The most its loads may take |
| `used_bytes` | What is reserved for them. It is in the `null` part too |
| `measured_bytes` | Its whole process with its caches, at the last look, or `null` |
| `counts_in_full` | Whether Berth cannot know now what it has in memory, so that the whole maximum is kept from other engines ([configuration.md](configuration.md), "Sharing the budget with oMLX") |

`times` of a load says how many seconds each part of it took, whatever started it. They are fractions, by the time Berth's own clock measured, and answer how long a model takes to load without a client that watches for it:

| Field | Value |
|---|---|
| `preparing_s` | While the catalog made the files ready. Always `null` with the local model source |
| `waiting_s` | Until the load was started: for room, for an engine that can load nothing, or for the old load to be gone |
| `loading_s` | From the start on the engine until it could answer, with what the engine does to warm up. The same time as "ready after" in the log. Only the last start counts, when one had to be repeated with the engine empty |

A phase the load has not been in is `null`, the current one has the time so far, and one that is over changes no more. When a load goes back to preparing or waiting, the new time is added to what it had.

`unloads_in_s` of a load is how many seconds are left until it is unloaded because nobody uses it, if no request comes before. It is a fraction too, and follows an edit of the idle unload time at once. Names that share a load have the longest of their times. It is `null` for a load that is resident or kept loaded when possible, has a request in flight, is drained, is not loaded, or whose engine is away. The load can go earlier: when its room is needed, by hand, or for the catalog.

`output_tokens_per_s` of a load is the rate of its last request that had one, as in [Recent requests](#recent-requests). It is `null` as long as there was none, and is not kept when Berth restarts.

`in_flight` of a load is how many requests have a place in it, and `queued` how many wait for one. `running_requests` lists those in flight, in the order in which they got their places:

| Field | Value |
|---|---|
| `id` | The id in the [log](configuration.md#the-log) lines of the same request |
| `name` | The workload or alias the client asked for. Several names can share one load |
| `endpoint` | Method and path, such as `POST /v1/chat/completions`, as Berth names them and not as they were sent |
| `age_s` | Seconds since the request got its place. The wait before that is not in it |
| `last_output_s` | Seconds since the engine last sent output of a streamed answer. `null` as long as there was none |
| `client_left` | `true` when nobody waits for the answer any more and the engine may still be working on it, so the place is still taken. The client is gone, or the request was stopped. It leaves the list once the place is free |
| `stopped` | `true` when the request was stopped by hand |
| `measurement` | `true` for a [measurement](#measuring-how-fast-a-name-answers), which is Berth's own request and has no client. Its `id` is the measurement's |

Only output counts for `last_output_s`: the status, pings, comments, progress and empty chunks do not. An answer that is not streamed has no output until it is complete, and one for images, video or speech never has any, streamed or not. For most of these all that comes before the result is progress. A transcription counts like text. Berth does not know beforehand whether an answer will be streamed, so `null` does not say which it is. A client that reads slowly holds the output back too, and `last_output_s` then goes on.

The list has no text of a request or an answer, no address and no key.

`failed` has the reason for each name whose last load failed, and `failed_at` the time by the same names, such as `2026-12-25T12:00:00+00:00`. A load counts as failed when the engine could not load the model, when it ended or lost the model by itself, and when the catalog refused. Both stay until a load for the name has worked. They also go when the name is deleted or leads to another load, and when Berth ends.

`events` has the last 50 things that happened to loads and to multi-model engines, newest first. The same event again counts up in its entry, which moves to the front. Requests are no events. The list is empty when Berth starts, and is not kept.

| Field | Value |
|---|---|
| `at` | When it happened, the last time |
| `times` | How often it has happened since `since` |
| `since` | The first time. The same as `at` when `times` is 1 |
| `names` | The names that the load had then. Empty for an engine, and for a load that no name used any more |
| `alias` | The load's alias, or `null` for an engine |
| `engine` | The engine's name |
| `text` | What happened, in a sentence for people, such as `writer is unloaded: its room is needed for coding`. The words may change from one version of Berth to the next |

There is no path, address, key or command in it. The catalog's reason for a refusal is the same in it as in `failed`, with `...` for what Berth does not repeat. What counts as the same event, and how the list differs from the log, is in [design.md](design.md), "The last events".

`by_command` of a load is `true` while a `POST loads` has asked for it and it is still `preparing` or `waiting`: then `cancel` can take that back.

`size_bytes` of a load is what is reserved for it now. It rises with what its requests take and falls again ([design.md](design.md), "Counting what a load uses"). `context_bytes` is how much of it is above the fixed part, for the context of requests and what else they take: 0 for speech, transcription, images and video. `task` is what the load is for. On an oMLX, what its process takes beyond its models counts for the model that was used last.

A load has `measured` beside `size_bytes`: `null` when it is not known, else `bytes` and `when`. With `now` it was measured for this answer. With `load`, which is what oMLX gives, it is from when the model was loaded, and what it has taken since is not in it. Both can be too low: [design.md](design.md), "Measured memory". What a load of text or sound takes beyond the fixed part of `size_bytes` is added to that at the next measurement. With `memory.keep_free_gb` both numbers also have a part in whether a load is held back and what is unloaded for it.

`host_memory` in state is about the whole host, other programs included:

| Field | Value |
|---|---|
| `total_bytes`, `available_bytes` | What it has, and what it can still give to programs. On macOS with the file pages that no engine needs any more ([configuration.md](configuration.md), "Free memory"). `null` when the system does not say |
| `keep_free_bytes` | `memory.keep_free_gb`, or `null` without it: then no load is held back for free memory ([configuration.md](configuration.md), "Free memory") |
| `gpu_limit_bytes` | What macOS lets the GPU use, read for this answer. `0` when no limit is set, so that the default of macOS applies. `null` on another system, and when Berth cannot read it |
| `gpu_limit_warning` | The warning that the memory budget is above that, or that the limit is above 95 % of the host's memory, or both, as one text for the operator, or `null`. Nothing goes by it ([configuration.md](configuration.md), "The GPU limit of macOS") |
| `not_given_back_bytes` | How much memory of engines that Berth had to kill did not come back, since Berth started. For an engine that an earlier Berth left, it is known up to 10 s after the start. `0` when none is missing, and always on another system than macOS |
| `not_given_back_warning` | The same as a text for the operator, or `null`. Nothing goes by it ([configuration.md](configuration.md), "Do not kill an engine on macOS") |

`engines` in state lists the engines whose process is not Berth's (oMLX), each with its `name` and:

| Field | Value |
|---|---|
| `answers` | Whether Berth can use it. When not, requests for its models wait up to the hold limit |
| `waits_for` | What keeps Berth from loading anything there now, or `null`: the engine does not answer or does not accept the key, it has a model in memory that Berth did not load, or it cannot list its models. In the last case requests for models that are not loaded are refused at once |
| `memory_pressure` | `soft` or `hard` while the engine says that it is short of memory, else `null`: also when it does not say, and while it does not answer. At `soft` oMLX lets no new requests begin and unloads idle models. At `hard` it can also abort requests. Berth looks every 2 s, so a shorter spell can be missed. It is only shown: what Berth loads, unloads, holds or refuses does not go by it |
| `problems` | Settings of the engine that act beside Berth ([configuration.md](configuration.md), "Setting up oMLX"), and why names that differ only in request settings take turns there now ("Engine options on oMLX" on the same page) |
| `others` | The models it has in memory that Berth did not load, each with `model`, the engine's name for it, and `measured_bytes`, or `null` when that is not known. Nothing is reserved for them |

`engine_versions` in state has one entry for each engine of the host config, with or without a loaded model. It is only shown: nothing in Berth goes by it.

| Field | Value |
|---|---|
| `name` | The engine's name |
| `version` | The engine's version, in its own form, or `null` when that is not known. Berth runs the program of an engine that it starts itself with `--version`, when Berth starts and when the program has changed. While a model is loaded, what `llama-server`, `mlx-serve` or Basalt itself gives counts instead. oMLX is asked once a minute and when it answers again, and its version stays while it is away ([design.md](design.md), "The versions of Berth and its engines") |
| `version_missing` | Why `version` is `null`: `asking` while there is no answer yet, also from an oMLX that has not answered since Berth started, or `not_said` when the program or oMLX gave no version. `null` with a version |
| `blocked_options_from` | The source of the engine that Berth's list of its options was made from, offered or blocked ([configuration.md](configuration.md), "Engine options"): `version`, or `null` when the source is not that of a version, `commit`, and the `date` it was read |

`catalog` in state is `null` with the local model source. With the catalog:

| Field | Value |
|---|---|
| `answers` | Whether the last question got an answer. When not, Berth goes on with what it has |
| `problem` | Why not, or `null` |
| `inventory_at` | When the catalog made the inventory in use, or `null` when there is none |

For a load of the catalog's, `revisions` names the exact revision of each file it was given, by role, and `dependencies` the alias of each file its model always needs, such as `mmproj` (a projector), `ple` (a per-layer embedding table) or `codec` (that of a speech model). One in the model's own files has the model's alias. They stay as they are when the alias moves. While its phase is `preparing`, the load has `preparing` with `done_bytes`, `total_bytes` and `problem`, each `null` when not known. It takes no memory yet.

A load has `waits_for` while its phase is `waiting`: what it waits for, such as room in the budget, free memory on the host, or that its engine can look for a new model only once the others there are unloaded. A load that is `loaded` has it while requests in its queue wait for memory, or for another model that was asked for before. It names the models that have to finish first or came before, and is for people to read. Else it is `null`. The loads that are drained for room have `draining` as `room`.

### Loading a model without a request

`POST /api/v1/loads` with the body `{"model": "<workload or alias>"}`. The name is found as in a request. The answer comes at once, however long the load takes: ask state for its `phase`. When the load ends without the model in memory, it is gone from state and the name is in `failed`, with the reason. It is not tried again.

| Situation | Answer |
|---|---|
| The name has no load, or one that is `unloading` | `202` with the new load, in the form it has in state. It starts when the old one is gone |
| It has a load in any other phase | `200` with that load, and no second one. A model in memory stays exactly as it is, its last use and a drain included |
| The name is unknown, cannot be served or can never fit | The status, `code` and reasons a request gets: [Errors](#errors) |
| The body has the wrong form | `400` with `code: invalid_body`. `reasons` lists what is wrong |

It is no request: it counts in no number of requests, sets no `last_request_at`, and the engine gets nothing to answer. It makes room as a request does, but waits without a limit, also while the engine can load nothing. `waits_for` says for what. Afterwards the model is unloaded after its idle time, counted from when it was loaded.

What was asked for is over when the load is `loading`, when `cancel` takes it back, and when its name is deleted or leads to another load. The load then goes on only for a request or a resident mark that needs it. `cancel` takes it back for every name of the load.

### Stopping a running request

`POST requests/<id>/stop` ends one request of `running_requests`. It needs no body. The answer is `202` with the request as it is in state, now `stopped`. It does not wait for the engine.

- **What the client gets**: when nothing of an answer was sent yet, a `400` with `code: request_stopped`. Otherwise Berth cuts the connection, so that the answer does not look complete. A stream that has sent only its status or pings counts as begun, and so does an answer of oMLX that takes over 2 s.
- **What the engine and the place do** is the same as when a client leaves. A stream with output, and a request for images, video or, on `mlx-serve`, speech, free the place at once. For any other the place stays taken until the engine is done, and state shows the request with `stopped` and `client_left`.
- Other requests of the load, the queue and the model are left alone. An unload or reload that waited for this request goes on.
- A measurement can be stopped in this way too. It then ends without a result.

| Status | `code` | When |
|---|---|---|
| `404` | `request_not_found` | No request with this id has a place: it is over, still waits in the queue, or never was. Nothing changes |
| `409` | `not_possible` | It was stopped already, or its client has left, so only the engine can end it |

### Measuring how fast a name answers

`POST /api/v1/measurements` with the body `{"model": "<workload or alias>"}`. Berth loads the model if it is not loaded, sends it one prompt of its own and measures the answer. The answer to the command comes at once: `202` with the `id`, the `name` and `age_s`, the seconds since it was asked for. Ask state for the result. What the values do not say, and why Berth measures at all, is in [design.md](design.md), "Why Berth measures how fast a model answers".

- **For the scheduler** it is an ordinary request to the load. It waits in the queue, keeps to the number of requests in parallel, and makes room by the same rules, so never by unloading a resident model or one with a request in flight. Like a load by hand it waits without a limit. Once the prompt is sent, it ends when the engine has sent no output for 10 minutes.
- **It is no use by a client**: it counts in no number of requests and sets no `last_request_at`. The idle time of the model counts from its end.
- **The prompt** is a text of about 1,000 tokens, the same on every host. A number in front of it is new each time, so that no engine has it in a cache. The answer has 256 tokens at most and is thrown away: neither is in state, the log or a file.
- `POST /api/v1/measurements/<id>/cancel` ends it, with `202` and the same three fields. It needs no body. The load stays, as when a client leaves.

| Status | `code` | When |
|---|---|---|
| `400` | `invalid_body` | The body has the wrong form. `reasons` lists what is wrong |
| `400` | `wrong_task` | The name is not for chat |
| `404` | `measurement_not_found` | For `cancel`: no measurement with this id is running |
| `409` | `already_measuring` | Another one is running. There is one at a time |
| `409` | `not_possible` | The context length of the name is below 2,048 tokens |
| The status a request gets | | The name is unknown, cannot be served or can never fit, or the host is reserved: [Errors](#errors) |

`measurements` in state has three parts, all kept in memory only, until Berth ends:

| Field | Value |
|---|---|
| `running` | The one that runs, with `id`, `name` and `age_s`, or `null`. Once it has a place in a load, that load has it in `running_requests` |
| `results` | The last result of each name, by name. It stays when a later measurement of the name comes to nothing, and when the name is deleted |
| `failed` | Each name whose last measurement came to no result, with `name`, `at` and the `reason`: the load failed, the engine failed or ended, it sent no output for 10 minutes, the measurement was cancelled, or the engine gives a context length below 2,048 tokens. When it had sent no output at all, the request can stay in `running_requests` with `client_left`, as when a client leaves |

A result has these fields. **`null` means not known, and nothing is `0` because of that.** Fractions have four digits that count:

| Field | Value |
|---|---|
| `name`, `at` | The name that was measured, and when the measurement ended |
| `alias`, `engine`, `draft`, `context_length` | Of the load that answered. `draft` is `null` when there is none, and `context_length`, that of one request as the engine gives it, where the engine has no such setting |
| `was_loaded` | Whether the model was loaded before |
| `loading_s` | As in `times` of the load. `null` when it was loaded before |
| `first_token_s` | From sending the request, which has its place in the load by then, to the first output. What counts as output is the same as for `last_output_s`, except that an event which only ends the answer is none |
| `prompt_tokens`, `cached_tokens` | How many tokens the prompt had, by the engine, and how many of them it had in a cache |
| `prompt_tokens_per_s` | The tokens that were not in a cache, divided by `first_token_s`. So the time for the first token of the answer is in it |
| `answer_tokens` | How many tokens the answer had, by the engine, with those of its thinking |
| `answer_tokens_per_s` | The tokens after the first one, divided by the time from the first output to the last. `null` for fewer than 16 tokens, or an answer that came within 0.05 s |
| `measured` | The most memory of the load that was measured before, meanwhile and at the end, in the form of `measured` of a load |
| `size_bytes` | What is reserved for the load |
| `other_work` | Whether anything else went on meanwhile that Berth knows of: `in_load`, another request in the same load, and `on_host`, another load that was loading or had a request |

### Reserving the host

For a program that needs the host to itself for a while, such as one that times the models. `POST /api/v1/reservation` with the body `{"for": "<who>", "seconds": <1 to 600>}`. `for` is shown to people and to the clients that are refused: one line of up to 80 characters. The answer is `201`:

| Field | Value |
|---|---|
| `id` | A secret that nobody can guess: whoever has it has the reservation. It is in this answer only, not in state and not in the log |
| `for` | As it was given |
| `until` | When it ends unless it is renewed, as a time of day |
| `seconds_left` | The same, for a program whose clock is not Berth's. Rounded up |

`reservation` in state is `null`, or has these fields without the `id`.

**While it lasts**:

- A request with an inference key needs the header `X-Berth-Reservation: <id>`. Without it, or with another id, it gets `503` with `code: host_reserved` at once. `POST measurements` gets that too. Requests that were running or held before go on, and so does a measurement that was asked for before. So wait until state shows none before you measure anything.
- `/v1/models`, the rest of the management API and the hooks work as always. `ready` there does not say that a request would be taken now.
- Berth loads nothing by itself: a resident model and one that is being reloaded wait until the reservation is over. `POST loads` and requests with the header load as always.
- **A resident model that is unloaded by hand is loaded again when the reservation is over.** At any other time an unload lasts until the next request or a restart. An unload that still waits for running requests at the end is taken back, when the model is resident. The same holds for a model that is kept loaded when possible, if there is room for it then.

**It ends** when its time is up, and when Berth restarts, so a program that dies leaves nothing behind. A program that needs longer renews it: `POST reservation/<id>` with `{"seconds": <1 to 600>}`, counted from now. It answers `200` with the fields above without the `id`. A renewal that succeeds proves that the reservation has held without a gap.

| Status | `code` | When |
|---|---|---|
| `400` | `invalid_body` | The body has the wrong form. `reasons` lists what is wrong |
| `404` | `reservation_not_found` | For a renewal or an end: it is over, or there never was one |
| `409` | `host_reserved` | For a new one: there is one already. `reservation` beside `error` says whose, with the fields it has in state |

An end answers `200` with the reservation as it was.

### Usage totals

`GET /api/v1/usage` adds up the requests to the endpoints for inference. Berth keeps the totals for each hour in UTC, also over a restart ([configuration.md](configuration.md), `usage_keep_days`).

| Parameter | Default | Meaning |
|---|---|---|
| `from`, `to` | The 7 days until now. With `to` alone, the 7 days before it | Times with a zone, such as `2026-12-23T00:00:00Z` or `2026-12-23T20:19:09.254Z`. In a URL the `+` of a zone is `%2B`. `from` is included and `to` is not. Both are widened to whole hours |
| `step` | `day` | `hour`, `day` or `month`, in UTC |
| `by` | Nothing | Which of `client`, `requested_model`, `alias`, `revision`, `engine` and `task` to keep apart, with commas. The rest is added up |

```json
{
  "state": "ok",
  "since": "2026-12-20T09:00:00Z",
  "from": "2026-12-23T00:00:00Z", "to": "2026-12-24T00:00:00Z", "step": "day",
  "rows": [
    {
      "start": "2026-12-23T00:00:00Z", "client": "story-app", "requested_model": "writing-quality",
      "answered": 40, "failed": 1, "refused": 0, "left": 2, "placed": 43,
      "input_tokens": 81230, "cached_tokens": 60110, "output_tokens": 15890, "tokens_unknown": 3,
      "wait_s": 12.4, "time_to_first_token_s": 31.0, "time_to_first_token_requests": 41, "total_s": 512.7
    }
  ]
}
```

| Field | Value |
|---|---|
| `state` | `ok`; `not_written` when the file cannot be written now, so that the newest totals are only in memory, and when it cannot be read either, the rows have only those; or `off` with `usage_keep_days: 0`, where `rows` is empty and `since` is `null` |
| `since` | The oldest hour that is kept, or `null` when there is none |
| `from`, `to`, `step` | What the rows are for |
| `rows` | One for each step and combination that had a request, in order of `start`. What is not written yet is included. In the first and the last step only the hours between `from` and `to` count |

A row has `start`, the columns named in `by`, and the numbers. A column that is not known is `null`:

| Column | Value |
|---|---|
| `client` | The name of its key ([configuration.md](configuration.md), "Keys that Berth keeps"), or `unnamed` |
| `requested_model` | What the client asked for: a workload or an alias |
| `alias`, `revision`, `engine` | Of the load that got the request. Without one, what the name stood for when the request ended, and `null` for a name that stood for nothing. `revision` is also `null` with the local model source |
| `task` | That of the endpoint, also when the model is for another one |
| `answered`, `failed`, `refused`, `left` | Requests by how they ended: the next table |
| `placed` | Requests that got a place in a load |
| `input_tokens`, `cached_tokens`, `output_tokens` | Tokens, as the engines count them. The cached ones are part of the input. An answer that a client left or that failed counts with what it had said by then |
| `tokens_unknown` | Requests with a place whose answer gave no counts, however they ended. Images, video and speech have no tokens and are not in it. Nor is transcription, of which Berth takes none |
| `wait_s` | Sum over the `placed` requests, from the arrival to the place, loading included. So the average wait is `wait_s / placed` |
| `time_to_first_token_s`, `time_to_first_token_requests` | Sum over the streamed answers that had output, from the place to the first of it, and how many these are. What counts as output is the same as for `last_output_s` |
| `total_s` | Sum over the `answered` requests, from the arrival to the end. So the average time is `total_s / answered` |

**Each request counts once, in the hour in which it ended:**

| Counts as | When |
|---|---|
| `answered` | The whole answer went to the client, with a status below 400 and no error in it |
| `failed` | An engine got the request, or should have, and no whole, good answer came back: it did not answer, gave an error, also as `400` or inside an answer with the status `200`, or stopped in the middle. Also when the request was [stopped by hand](#stopping-a-running-request), when Berth cut the answer off because it stopped, and when Berth itself failed |
| `refused` | Berth gave the error, and no engine got the request: the hold limit, a load that failed, a name that cannot be served, the wrong task, a form that Berth cannot use for this model, a host that is reserved, or Berth stopping |
| `left` | The client went away first, while it waited or during the answer |

Not counted: `GET /v1/models`, a request without a valid key, one whose body or model name Berth cannot read, one that names adapter files, one with a name that Berth does not know, and Berth's own [measurements](#measuring-how-fast-a-name-answers).

**Tokens are what the engine says in its answer**, and the last counts in it are the ones that hold. A stream often has them only when the client asks with `stream_options.include_usage`: chat and completions from oMLX, and completions from `mlx-serve`. Without that such requests count under `tokens_unknown`, and Berth does not add it to a request. A compressed answer is not known either.

**A parameter that Berth cannot use gets `400`**, and the message names it. So does a question with more than 10,000 rows as its answer.

### Recent requests

`GET /api/v1/requests` lists the requests that ended last, newest first. Listed are those that the [usage totals](#usage-totals) count, refused and failed ones too, and no measurements. Berth keeps the last 1,000 in memory only, whatever `usage_keep_days` says, and forgets them when it ends ([design.md](design.md), "Recent requests").

| Parameter | Default | Meaning |
|---|---|---|
| `limit` | 100 | The most records in the answer, from 1 to 1,000 |
| `before` | Nothing | Only records with a lower `seq`: the `next` of the answer before |

```json
{
  "requests": [
    {
      "seq": 42, "id": "3f2a9c1e", "ended_at": "2026-12-31T12:00:00Z",
      "client": "story-app", "requested_model": "coding",
      "alias": "qwen3-coder", "revision": null, "engine": "llama-server",
      "task": "chat", "outcome": "answered",
      "total_s": 4.2, "wait_s": 0.01, "time_to_first_token_s": 0.4,
      "input_tokens": 1200, "cached_tokens": 800, "output_tokens": 300,
      "output_tokens_per_s": 81.5
    }
  ],
  "next": 42
}
```

`next` is the `before` for the next older page, and `null` when there is nothing older.

| Field | Value |
|---|---|
| `seq` | Counts up from 1 since Berth started, in the order in which requests ended |
| `id` | The id in the [log](configuration.md#the-log) lines of the same request |
| `ended_at` | When it ended, in UTC |
| `client`, `requested_model`, `alias`, `revision`, `engine`, `task`, `outcome` | As the columns and counts of the [usage totals](#usage-totals). `alias`, `revision` and `engine` are `null` when not known |
| `total_s` | Seconds from the arrival to the end |
| `wait_s` | Seconds from the arrival to the place in a load, loading included. `null` when it got none |
| `time_to_first_token_s` | Seconds from the place to the first output of a streamed answer. `null` when there was none |
| `input_tokens`, `cached_tokens`, `output_tokens` | As the engine counts them ([usage totals](#usage-totals)); the cached ones are part of the input. All three are `null` when the answer gave no counts, when no engine got the request, and for images, video, speech and transcription. `null` is not 0 |
| `output_tokens_per_s` | (`output_tokens` - 1), divided by the seconds from the first output to the end. Only for `task` `chat`, `outcome` `answered`, a streamed answer with output and more than one output token; else `null` |

The records have no text of a request or an answer. **A parameter that Berth cannot use gets `400`**, and the message names it.

### Entries

| Field | Of | Value |
|---|---|---|
| `reasons` | All three | Why the entry cannot be served, empty when it can. The entry is kept |
| `served` | Models, workloads | What a request gets, with every default filled in, and the memory it counts for. `engine_from` says what chose `engine`: `workload`, `model_default`, `catalog` (the user's suggestion there) or `host` (`default_engine`). `next_engine` is the engine a changed suggestion sends the name to once its load is gone, else `null`. `options` has the engine options, and `custom_options` the names of those from the [custom options](configuration.md#custom-options) file, which are not in `options`. `prompt_cache` is what `splash` keeps of prompts on disk, else `null`. `size_stated` says whether that is `memory_gb` or an estimate. `on_demand_bytes` is how much of the files is not in it, because the engine reads that only when it needs it, mostly 0. `null` when the name cannot be served |
| `engine_by_default` | Models | For each task, the `engine` and `engine_from` a request gets when neither the workload nor the model default names an engine, or `null` when there is none, as when the type of `default_engine` is in `incompatible_engines` |
| `switches_with` | Workloads | Workloads that need the same model with other load settings, or under another alias, on a multi-model engine, so that each request would switch it |

A name can have both `reasons` and `served`: its files were there and are missing now, or the catalog no longer has a model for it that can be served. It answers while it is loaded.

With the catalog, `models` holds its models, and each has `revision`, `size_bytes`, `on_demand_bytes` (how many of them are a table that `llama-server` can read when it needs it, or `null`; dependencies and drafts have it too), `context_length` (the most tokens the model was made for, or `null` when the catalog does not say), `context_bytes_per_token` (what one more token of a request takes in memory, or `null`; drafts have it too), `on_serving_tier`, `engines`, `suggested_engines`, `incompatible_engines`, `dependencies` and `drafts` in place of the files. Each draft has `incompatible_engines` too. That list is empty when the catalog does not send it. The models are not Berth's to change: `PUT` and `DELETE` on a model, and `GET files`, get `409` with `code: models_from_catalog`. Registered models stay in `workloads.json`, and in an export and import.

`problems` lists what is wrong with the host itself, such as a missing model folder, and why Berth does not use the catalog's latest inventory or cannot keep it on disk.

### The context length of an entry

`served` of a workload or model has `context` beside `context_length`. It is `null` where the engine has no such setting:

| Field | Content |
|---|---|
| `supported` | The supported context length, or `null` when it is not known |
| `bound` | What keeps it from being longer: `model`, `memory` or `engine` |
| `model` | What the model was made for, or `null` |
| `set_by` | Where `context_length` comes from: `profile` (the workload or the model default), `supported`, `engine` (its default) or `load`: the engine picks it when it loads the model, and `context_length` is `null` until a load in State has it |
| `warnings` | Why a length that somebody set may not work, as sentences without a full stop. It is used all the same |
| `picked_at_load` | `true` when the engine picks the length unless somebody sets one, as Splash does. `supported` is then `null` |
| `sized_at_load` | `true` for chat on `llama-server`, when the catalog gives the numbers: `context_length` is the most, and each load gets what fits in the memory that is free then |

`POST context-length` gives the same for an entry that is not saved, so that a form can show it:

```json
{ "alias": "coder", "workload": "coding", "engine": null, "profile": { "parallel": 2 } }
```

Without `workload` the question is about the model default of `alias`. `engine` and `profile` may be left out. The answer has `engine`, `context_length`, `context` as above and `reasons`. When the entry could not be served, the first three are `null` and `reasons` says why. Whether the model fits in the memory budget is not checked here. A question that cannot be read gets `400`.

### Edits

Every `PUT`, `DELETE` and import has `?version=`, the version it is based on, and answers with all entries as they are afterwards. An edit is written to disk before it is used, and applies to requests that arrive after it. Requests in flight or queued finish on the load they were given.

| Status | `code` | When |
|---|---|---|
| `400` | `version_required` | There is no `version` |
| `400` | `invalid_entry` | The body or the name has the wrong form. `reasons` lists what is wrong |
| `404` | `entry_not_found` | There is nothing with this name to delete |
| `409` | `models_from_catalog` | The models come from the catalog |
| `409` | `stale_version` | Something was edited since. `entries` holds the current ones |
| `409` | `confirm_needed` | The edit affects more than its own entry, and nothing is saved yet. Send it again with `&confirm=true` to go ahead. `unavailable` lists names that could no longer be served, with the reasons; `switches_with` as above; `replaces` what an import would remove or change |
| `422` | `cannot_be_served` | The entry cannot run on this host, or the resident models would not fit together. `reasons` says why |
| `500` | `not_saved` | The file cannot be written. Nothing has changed |

### Settings

`GET settings` has the `settings` that count now, their `version`, and `problems`: why some in `settings.json` cannot be used. `memory` is `null` when that leaves no budget. `after_restart` lists the settings that are kept and count only after a restart: `models.source`, until Berth is restarted, or nothing. The source in use is `model_source` of `GET host`. What each means is in [configuration.md](configuration.md#settings-that-berth-keeps).

```json
{
  "version": "5f0c2d9a7b1e4c36",
  "settings": {
    "memory": { "budget_gb": 110, "keep_free_gb": 8 },
    "hold_s": 120,
    "drain_after_s": 30,
    "log_level": "info",
    "model_list": { "hide_without_workload": false, "hide_unservable": false },
    "models": {
      "source": "local",
      "folders": ["/opt/models"],
      "default_engine": { "gguf": "llama-server", "mlx": "omlx" }
    },
    "catalog": { "url": null, "inventory_poll_s": 30 },
    "hooks_listen": null,
    "usage_keep_days": 400,
    "listen": "192.0.2.20:8080",
    "public_url": "https://berth.example.lan",
    "trusted_proxies": [],
    "ui": true,
    "openid_connect": null,
    "engines": {
      "llama-server": {
        "type": "llama-server",
        "program": "llama-server",
        "ports": "9100-9119",
        "formats": ["gguf"],
        "overhead_factor": 1.2,
        "overhead_gb": 0,
        "options": { "cache-ram": 4096 },
        "settings": ["task", "context_length", "parallel", "options"],
        "context_length": { "default": 16384, "max": 131072 },
        "start_timeout_s": 300
      }
    }
  },
  "programs": [{ "name": "llama-server", "type": "llama-server", "found": true }],
  "custom_options": { "engines": { "llama-server": ["threads-http"] }, "models": {}, "workloads": {} },
  "from_host_config": { "openid_connect": null },
  "after_restart": [],
  "on_trial": null,
  "problems": []
}
```

`from_host_config` has the `openid_connect` of the host config, without the path of the secret's file, or `null`. **It goes before the one in `settings`**, which is what Berth keeps. That one can still be changed and does not count meanwhile ([configuration.md](configuration.md#openid-connect-in-the-host-config)).

`programs` are those of the host config that an engine's `program` can name, and `found` says whether the program is there now. **No answer has the path of one**, and another program cannot be given. `custom_options` has the names of the options from the [custom options](configuration.md#custom-options) file, which Berth does not support, by engine, model and workload. No answer has their values. Neither can be changed here, and `PUT settings` does not take them. What each setting of an engine means is in [configuration.md](configuration.md#engines).

`PUT settings?version=<version>` replaces all of them, the engines too: an engine that is left out is removed. It answers as `GET settings` does. The body is `settings` as above, or an export. `memory.budget_gb`, `models` and `engines` are required, and what else is left out gets its default, which for `catalog.url` and `hooks_listen` is none. It is written to disk before it counts, and counts without a restart, but for `models.source` and `usage_keep_days`, which are in `after_restart` until then. Of `usage_keep_days`, `openid_connect`, `listen`, `public_url`, `trusted_proxies` and `ui`, one that is left out stays as it is.

**A change of `listen`, `public_url`, `trusted_proxies` or `ui` is on trial** for 5 minutes ([configuration.md](configuration.md#a-change-of-how-berth-is-reached)). `on_trial` then has the names of the changed `settings`, `until` when, and `before`, the values that Berth goes back to. Signing in with the new ones keeps them. So does `POST settings/addresses/keep`, without a body, sent to the new address with the admin key or from a page that is signed in there. It answers as `GET settings` does. Its errors:

| Status | `code` | When |
|---|---|---|
| `409` | `nothing_on_trial` | No change is on trial: it was kept already, or the time was over |
| `409` | `not_reached_by_them` | The request came to the old address, or from a page that the new settings do not allow |
| `500` | `not_saved` | The file cannot be written. The change stays on trial |

The errors are those of [Edits](#edits), with these differences: `stale_version` has the current ones in `settings`, `confirm_needed` has only `unavailable`, and `cannot_be_served` means that the settings do not fit together or this host, with the reasons: [configuration.md](configuration.md#settings-that-berth-keeps) lists them. This `version` is not that of the entries. State has it as `settings_version`.

### Keys

What each key is for, and what Berth refuses, is in [configuration.md](configuration.md#keys-that-berth-keeps). **No answer holds a key**, and none can be asked for. The admin key is not here.

| Endpoint | Body | What it does |
|---|---|---|
| `GET keys` | | Which keys there are |
| `POST keys/inference` | `{"key": "<key>", "client": "story-app"}` | Adds an inference key. `client` can be left out |
| `PUT keys/inference/{id}` | `{"key": "<key>", "client": "story-app"}` | Replaces the key, which gets a new `id`. Without `key`, only the name changes. `client` is required, and `null` for none |
| `DELETE keys/inference/{id}` | | Removes it. Running requests go on |
| `PUT keys/catalog`, `DELETE keys/catalog` | `{"key": "<token>"}` | Sets or removes the catalog's token |
| `PUT keys/openid-connect`, `DELETE keys/openid-connect` | `{"key": "<secret>"}` | The same for the client secret of [OpenID Connect](configuration.md#signing-in-with-openid-connect) |
| `PUT keys/engines/{name}`, `DELETE keys/engines/{name}` | `{"key": "<key>"}` | The same for the key of an oMLX, by the name of the engine |

All of them answer as `GET keys` does:

```json
{
  "version": "0b6c1d52e9f7a834",
  "inference": [
    { "id": "3f9a0c1be25d7846", "client": "story-app", "set_at": "2026-12-28T18:04:11+00:00" }
  ],
  "catalog": null,
  "engines": { "omlx": { "set_at": "2026-12-28T18:04:11+00:00" } },
  "openid_connect": null,
  "from_host_config": [],
  "problems": []
}
```

`from_host_config` has `openid_connect` when the host config names a file with the client secret. That secret goes before the one kept here, which `openid_connect` is about.

`set_at` is when Berth was given the key, or took it over. `catalog` and each engine are `null` without a key. `engines` has every `omlx` engine, and any other name for which there is still a key. `id` is random and has nothing to do with the key. `problems` says why `keys.json` cannot be used, or that the catalog's token is missing.

Each edit needs `?version=` from the last answer. State has it as `keys_version`, and it is not that of the entries or settings. An edit is written to disk before it counts, and counts at once. The errors:

| Status | `code` | When |
|---|---|---|
| `400` | `version_required` | Without `?version=` |
| `400` | `invalid_entry` | The body is not as above, or the name of the client is not allowed: that reason begins with `Client:`. With `reasons` |
| `400` | `invalid_key` | The key cannot be used. With `reasons` |
| `404` | `key_not_found` | No such key, or no such `omlx` engine |
| `409` | `stale_version` | A key was changed since. The current ones are in `keys` |
| `500` | `not_saved` | The file cannot be written. Nothing has changed |

### The web UI

`GET /` is the web UI, and its files are under `/ui/`. They need no key, because they hold nothing about the host: the page asks for the admin key, signs in with it once, and gets all it shows from the management API. Berth sends them with headers that let the page load nothing from elsewhere and let no other page put it in a frame. With `ui` off they do not exist.

### Browser sessions

For the web UI. They do not exist when `ui` is off.

| Endpoint | What it does |
|---|---|
| `POST session` | With the admin key as in any request: sets the cookie `berth_session`, good for the management API for 12 hours |
| `DELETE session` | Ends it |
| `GET session` | Whether this browser is `signed_in`, the `name` of who did with OpenID Connect, or `null`, and whether `openid_connect` is set up. **Needs no key**, because the page asks before anybody has signed in |
| `POST session/openid-connect?page=/models` | Begins a sign-in with [OpenID Connect](configuration.md#signing-in-with-openid-connect) and gives the `url` at the provider that the browser has to open. `page` is the part of the address after `#` to come back to. Needs no key, and must come from Berth's own page. `502` with a `code` below when it cannot begin |
| `GET session/openid-connect` | Where the provider sends the browser back to. Sets the same cookie and leads to `page`, or to `#/sign-in/<code>` when nobody has signed in |

The codes: `not_in_the_group`, `not_signed_in` (the provider sent no code), `not_begun_here` (another browser, over 10 minutes, or changed settings), `not_set_up`, `provider_away`, `provider_refuses` and `provider_unusable`.

- A session also ends when Berth restarts and when what it began with does not count any more: its admin key is taken out of the key file, or the settings or client secret for OpenID Connect change.
- Signing in, and any request with a session that is not a `GET`, must come from Berth's own page: the browser's `Origin` has to be the address the UI is opened at. Otherwise it gets `403` with `code: cross_site`. Requests with a key are not checked for this, because another page cannot send one.
- That address is `public_url`. Without one, it is the request's `Host` over `http`, or what `X-Forwarded-Host` and `X-Forwarded-Proto` say when the request comes from one of `trusted_proxies`. No other forwarded header is read. The cookie is marked `Secure` when the address is `https`.

## Errors

Berth's own errors have the shape OpenAI clients expect: `{"error": {"message", "type", "param", "code"}}`. An error from the engine is passed on like any answer, with its status. oMLX gives an answer that is not streamed and takes over 2 s the status `200` early, so an error after that is only in its body.

| Status | `code` | When |
|---|---|---|
| `400` | None | The body is not a JSON object with one `model` name, or cannot be decompressed. On the endpoints for image edits and transcriptions: it is not a form with one part `model` that Berth can read for certain |
| `400` | None | A request for images, video, speech or transcription names adapter files |
| `400` | `wrong_task` | The model is for another task than the endpoint |
| `400` | `no_such_endpoint` | The model's engine does not have the endpoint: Basalt has no `/v1/completions`. Nothing is loaded |
| `400` | `request_stopped` | The user stopped this request by hand, before any of its answer was sent. Nothing is wrong with the request |
| `401` | `invalid_api_key` | No key or session, or one that does not open this endpoint |
| `404` | `model_not_found` | No workload or alias has this name |
| `404`, `405` | None | No such endpoint, or not with this method |
| `413` | None | The request is above 128 MB, after decompression |
| `502` | `load_failed` | The engine did not start, could not load the model, ended, or no longer has the model in memory. The next request tries again |
| `502` | None | The engine did not answer a request that was forwarded to it |
| `503` | `model_not_ready` | The hold limit passed. The message says what the request waited for, such as an engine that does not answer or the catalog making the files ready, with its progress. With `Retry-After: 10`, or the catalog's number while it does that. A load goes on, and so does a copy |
| `503` | `model_not_ready` | At once, without a hold: the model is not loaded and its engine, an oMLX that cannot list its models, can load nothing now. With `Retry-After: 10` |
| `503` | `model_unavailable` | The name cannot be served, can never fit, or the catalog refuses to make its files ready, with its reason. In that reason, `...` stands for what Berth does not repeat, such as a folder or an address. No `Retry-After`: trying again is no use |
| `503` | `host_reserved` | At once: the host is reserved, and the request does not name that reservation. `Retry-After` is what is left of it, though it can be renewed or ended before |
| `503` | `shutting_down` | Berth is stopping. With `Retry-After: 10` |

When the engine ends in the middle of an answer, or the user stops the request then, Berth cuts the connection, so that the answer does not look complete.

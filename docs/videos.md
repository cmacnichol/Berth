# Videos as MP4 files

`berth videos` is the **converter**: an optional program that comes with Berth and is off unless you start it. It is for clients that want OpenAI's `/v1/videos` and an MP4, such as Open WebUI. The engine's own answer is neither ([http-api.md](http-api.md#video)).

It is a client of Berth like any other. Berth loads the model, keeps the memory budget and counts the use as always, and knows nothing of the converter. Why it is a program of its own is in [design.md](design.md), "The converter for videos".

It ran on macOS on 2026-12-29 with LTX-2.5 on a real `mlx-serve` behind Berth, and on Windows with a fake engine and the request code of Open WebUI 0.14.3. **It has not run with a whole Open WebUI, or as a service, yet.**

| On an M5 Max with 128 GB | From the request to the MP4 |
|---|---|
| 1 second at 768x512, with loading the model | 18 s |
| 4 seconds at 1280x704 | 96 s |
| 2 seconds at 768x512 from a first picture | 23 s |

In these times the converter's own part, from the first picture that came to the finished file, was under 3 s. It took up to 91 MB of memory, and `ffmpeg` up to 286 MB.

## Set it up

1. Have an engine and a model for video in Berth: [configuration.md](configuration.md), "An `mlx-serve` engine for video". Try it with a request to Berth first.
2. Install `ffmpeg` with the encoder `libx264`, for example `brew install ffmpeg`.
3. Copy [berth-videos.example.yml](../config/berth-videos.example.yml) and put in real values. It is a file of its own, not a part of the host config.
4. Start it: `berth videos --config <path>`. It ends with exit code `1` and the reason when it cannot start, and with `0` after Ctrl-C or `SIGTERM`.

As a service, copy the example of Berth's own service ([configuration.md](configuration.md#as-a-service-on-macos)) with another label or name, `videos` in place of `serve`, the path of this file and another log file. It needs no long time to stop. It may run under the same account as Berth. The order in which the two start does not matter.

## Settings

| Setting | Default | What it is |
|---|---|---|
| `folder` | Required | An absolute path, for the videos and for nothing else. The last part of it is made when it is missing |
| `listen` | `127.0.0.1:8090` | An IP address and a port. Clients on other hosts need another address than this one |
| `berth` | `http://127.0.0.1:8080` | Where Berth listens for clients, without `/v1` |
| `ffmpeg` | Looked for in `PATH`, `/opt/homebrew/bin` and `/usr/local/bin` | An absolute path |
| `default_size` | `1280x704` | For a request without `size` |
| `default_seconds` | `4` | For a request without `seconds`, 1 to 60 |
| `keep_minutes` | `60` | How long a video can be fetched, and a failed job be asked about |
| `max_waiting` | `3` | How many jobs may wait while one is made. More get `429` |
| `wait_minutes` | `15` | How long a job asks Berth again while Berth is busy or away |
| `limit_minutes` | `60` | How long one job may take from the moment it is its turn, with that wait |

## Keys

The converter has no keys of its own and no setting for one. **A client gives it an inference key of Berth**, and the converter uses that key for the request to Berth. So Berth's usage totals and log name the right client, and a key that is removed in Berth starts no more videos. Until its last video is deleted, it can still fetch those.

A job is known only to the key it was made with. To others it does not exist.

## Open WebUI

In its settings for videos, add a connection of the type OpenAI:

| Field | Value |
|---|---|
| URL | `http://<listen address of the converter>/v1` |
| Key | An inference key of Berth, best one of its own with the client name `open-webui` |
| Models | Leave it empty: it finds those for video by itself. A name that is [hidden in the model list](configuration.md#the-model-list) has to be typed in |

- **It gives up after 15 minutes**, waiting included. For longer videos set `VIDEO_GENERATION_TIMEOUT` in its environment, in seconds. The video is made all the same.
- It keeps a copy of its own, so `keep_minutes` can be short.
- It cannot stop a video: it sends nothing when somebody cancels.
- Do not put the LLM gateway between, unless it is known to pass `/v1/videos` on.

With a reverse proxy, give the converter a host name of its own. If it has to share Berth's, sending only `/v1/videos` to it works too, but then the models have to be typed in, because `/v1/model/info` goes to Berth.

## What it answers

Every path works with and without `/v1`. All but `/health` need a key. Errors have [the shape of Berth's](http-api.md#errors).

| Endpoint | What it does |
|---|---|
| `POST /v1/videos` | Makes a job and answers at once with its video object. A form, or JSON when there is no first picture |
| `GET /v1/videos/{id}` | The video object: `status` is `queued`, `in_progress`, `completed` or `failed`, with the reason in `error.message` |
| `GET /v1/videos/{id}/content` | The MP4, or `409` while there is none. Parts of it can be asked for with `Range` |
| `GET /v1/videos` | All jobs of this key, the newest first |
| `DELETE /v1/videos/{id}` | Deletes the job and its video. One that waits is taken out, and one that is being made is stopped, in the engine too |
| `GET /v1/models`, `GET /v1/model/info` | The names in Berth that are for video. The second has the form of LiteLLM, which Open WebUI reads |
| `GET /health` | `{"status": "ok"}` while the converter runs. It says nothing about Berth |

`progress` in the video object is rough: up to 50 for the steps of the engine, which do not take equally long, and the rest while the pictures arrive. It stands still at 50 while the engine turns its result into pictures, 16 s for the 4 seconds above.

| Field of a request | |
|---|---|
| `prompt` | Required, up to 8,000 characters |
| `model` | A name in Berth. May be left out when there is only one for video |
| `size` | Such as `1280x720`. The engine rounds each side down to a multiple of 32, so this becomes 1280x704. The video object has the real size once it is known |
| `seconds` | Up to 60, also with a fraction. The nearest length that the model can make is taken: 4 become 4.04 |
| `input_reference` | The first picture, as a file: PNG, JPEG or WebP, up to 32 MB with the rest of the form. One that cannot be read fails the job, where the engine alone would leave it out without a word |
| `seed`, `num_frames`, `decoder`, `pipeline` | Passed on to the engine: [http-api.md](http-api.md#video). `num_frames` counts before `seconds` |
| `user` | Taken and not used |

Any other field is refused with `400`. How long a video may be is up to the engine and the model's `memory_gb`. A job that asks for too much fails with the engine's reason.

## Jobs

- **One video is made at a time**, in the order of the requests, whatever the model.
- When Berth answers `503` with `Retry-After`, or not at all, the job asks again for `wait_minutes`. Any other error ends it.
- **Jobs are in memory only.** When the converter stops, all of them are gone, and it deletes their videos. After a crash the next start does that.

## What it keeps

The finished videos are files in `folder` for `keep_minutes`, not encrypted. Nobody but the account it runs under can open the folder when the converter has made it. While a video is made, its parts are there too, and a first picture can be in the system's folder for temporary files. The converter deletes only files with names like its own, and nothing in `folder` needs a backup.

Prompts are never written to a file. The log has the start of each job's id, the model, times and the kind of an error, and no prompt, picture or key.

# Video with mlx-serve

**Read in the source of 26.12.6 and the model cards on 2026-12-28, then run on macOS on 2026-12-29 with LTX-2.5 8-bit.** The question: can `mlx-serve`, which Berth already runs, be the engine for video, in place of [Rapid-MLX](https://github.com/raullenchai/Rapid-MLX) ([issue 194](https://github.com/cmacnichol/Berth/issues/194)) or beside it?

**Yes, and with less work in Berth than Rapid-MLX**: a video is one request that stays open until the answer, as a picture is. Rapid-MLX answers at once with a job that the client asks about later.

## The two engines

| | `mlx-serve` 26.12.6 | Rapid-MLX 1.2.4 (run with Wan) |
|---|---|---|
| Request | `POST /v1/video/generations`, JSON, open until the video is there. `stream: true` sends progress | `POST /v1/videos`, a form. Then `GET /v1/videos/{id}` and `/content` |
| Answer | Raw pictures (`rgb8`) and sound (`pcm_s16le`) as base64 in JSON. **The client has to make the MP4** | An MP4 file, kept by the engine |
| Largest answer | 768 MiB of raw pictures, a third more as base64. More is refused before the work | Not looked into |
| Models | LTX-Video 2.3 and 2.5, MiniMax-H3 | Wan, LTX, CogVideoX-Fun, HunyuanVideo and others |
| Sound | Made with the video | Not with Wan |
| Model by path | Yes, as its image models. Works with the catalog's folders | No, by name in a Hugging Face cache |
| A client that leaves | It stops at the next step, streamed or not | The job goes on. `DELETE` ended one in 1.2 s |
| Does it say that it is working | Its running count is of text requests. Jobs for media have a queue of their own | Yes, `activity.in_flight` |

## Models and their licences

| Pack | Size | |
|---|---|---|
| `ddalcu/LTX-2.5-MLX-Serve-8bit` at 1f421f1b | 64.1 GB | The better one by its card. With the diffusion decoder |
| `ddalcu/LTX-2.5-MLX-Serve-4bit` at e8f8c97c | 38.8 GB | More errors in fine texture, about as fast |
| `ddalcu/MiniMax-H3-FL2VA-MLX-Serve-4bit` and `-8bit` | 41.1 and 70.1 GB | **Not licensed for use in the United States, the European Union, the United Kingdom and South Korea** |

- **LTX-2.5** has the LTX-2.x Community License: free of charge below 10 million US dollars of yearly revenue, with rules for use, such as saying that a video is machine-made.
- LTX-2.5 needs no other repository. LTX 2.3 needs a text encoder from another one.
- A pack holds two transformers, and one is loaded at a time. So the 8-bit pack needs about 43 GB by its files, and working memory for the pictures on top, which the engine itself does not count.
- Its card names 2 min 55 s for 97 frames at 768x512 with 8 steps, on an M4 Max.

## Request fields of LTX

`prompt`, `num_frames` (default 9), `width` and `height` (384x256), `steps`, `seed`, `pipeline` (`one_stage`, `two_stage`, `two_stage_hq`), `stage2_steps`, `cfg_scale`, `cfg_audio_scale`, `stg_scale`, `first_frame_image`, `last_frame_image`, `audio`, `decoder` (`conv`, `diffusion`) and `preview`. The two-stage pipelines need a width and height that 64 divides. A `first_frame_image` that cannot be read is ignored without an error. Always 24 pictures a second. `lora_path` and `lora_paths` name files on the host, as for images: Berth has to refuse them.

## What was measured

On an M5 Max with 128 GB. `mlx-serve` alone, on loopback, with its defaults (`w8a8` on, `one_stage`, `conv`), one run each. "Most memory" is that of the process and can include buffers it keeps for reuse. Between videos it holds 28 to 31 GB.

| Video, 24 frames a second | Time | Most memory | Answer |
|---|---|---|---|
| 768x512, 25 frames, first after the start | 15.8 s | 43 GB | 39 MB |
| The same again | 12.7 s | 43 GB | 39 MB |
| 768x512, 97 frames | 38.5 s | 48.1 GB | 153 MB |
| 768x512, 121 frames, a person who speaks | 46.4 s | 47.2 GB | 191 MB |
| 1280x704, 97 frames | 94.9 s | 62.1 GB | 350 MB |
| 1920x1088, 49 frames | 122.0 s | 64.5 GB | 410 MB |
| 1280x704, 241 frames | 324.6 s | **96.3 GB** | 870 MB |

Decoding takes most of the time: 285 of the last 325 seconds.

| Another setting, 768x512 with 97 frames | Time | Most memory | |
|---|---|---|---|
| Defaults | 38.5 s | 48.1 GB | |
| `no-w8a8` | 54.0 s | 50.4 GB | Nearly the same picture, so `w8a8` stays on |
| `decoder: diffusion` | 42.2 s | 56.0 GB | A slightly different picture, not clearly better |
| `pipeline: two_stage` | 109.8 s | 51.0 GB | Another scene, with a calmer camera |

- **Quality** was judged from four frames of each video, for one prompt. They were sharp and steady, and clearly better than Wan 2.2 with Rapid-MLX. The sound was measured and not listened to: loud for speech and thunder, very quiet for a fox in snow.
- **A client that leaves** ended the work after 1.2 to 3.8 s while it generated, and after 7.3 s while it decoded.
- **Two requests at once** were made one after the other.
- **It does not say that it is working**: its count of running requests stayed 0.
- A video from a first picture worked. 770x510 became 768x480, and 26 frames became 25, without an error.
- The 300 s of `--timeout` did not end the video that took 325 s.

Through Berth, with the model registered by its folder:

- 25 frames took 20.1 s with loading, and 97 frames 42.9 s, streamed. Other small models ran on the host at that time.
- **Berth itself stayed below 95 MB** while it passed on 153 MB. It reads only the short lines of the answer.
- A client that left freed its place at once. The next request, for an image model, unloaded the video model and had its picture after 6.3 s.

## Still open

- The LLM gateway and a reverse proxy may have limits for so long a request and so large an answer.
- Clients that expect OpenAI's `/v1/videos` or an MP4 need a program between.
- `two_stage_hq`, a last picture and `preview` were not tried, and neither were the other packs.

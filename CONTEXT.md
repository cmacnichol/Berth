# Berth

Berth is the front door for the inference engines on one inference host. Hostnames and addresses in this repo are examples (`*.example.lan`, `192.0.2.0/24`).

## Language

**Front door**:
The service a model request arrives at on the inference host. It finds the model and engine behind the requested name, has the model made ready, loads it and forwards the request. Berth is a front door.
_Avoid_: "gateway" (the LLM gateway sits in front of the front door), "proxy"

**Inference host**:
The machine that runs the engines. One front door per inference host.

**LLM gateway**:
The router clients use to reach every inference host and any cloud provider. It is a client of the front door.

**Client**:
Who holds an inference key, by the name that the operator gave the key, or `unnamed`. Several keys can have one name. The LLM gateway is one client, whoever sends the request to it.
_Avoid_: "user"; taking it from anything in the request

**Catalog**:
The service that owns the model files and says which models exist and where they are. It is optional. ModelHarbor is the catalog Berth is built against. Berth never opens or changes a model file.

**Model source**:
Where Berth learns which models exist: **local** (models registered in Berth) or **catalog**. One of the stored settings; one at a time, and another counts after a restart.

**Registered model**:
A model the user has given Berth by alias and path, with the local model source. The user puts the files on disk.
_Avoid_: "artifact" for this; an artifact is the catalog's

**Engine**:
One configured inference server on the inference host, such as oMLX or llama.cpp `llama-server`. A multi-model engine holds several loaded models in one engine instance; a one-model engine has one engine instance per loaded model.
_Avoid_: "engine" for one running process (that is an engine instance)

**Engine instance**:
One running process of an engine. Berth starts and stops the instances of a one-model engine. A multi-model engine's instance is kept running by the service manager, and Berth only loads and unloads models inside it.

**Artifact**:
One exact model in the catalog: a repository, commit, format and file list. The catalog names each by an **alias**.

**Converter**:
The optional program `berth videos`, which makes MP4 files of the videos that engines make. It is a client of Berth and no part of the front door.
_Avoid_: "plugin", "bridge"

**Workload**:
A stable name a client asks for, which Berth maps to one artifact or registered model, an engine and an engine profile. Workloads belong to Berth, on each inference host, with or without a catalog. Changing what a workload points to swaps the model without touching clients.
_Avoid_: "alias" for this; an alias names an artifact

**Task**:
What a load is for: chat, embeddings, rerank, images, video, speech or transcription. An engine profile sets it, and a load serves one task. **Images** is making pictures, from text or by changing a picture the client sends. A model that reads pictures and answers in text is for chat. **Video** is making moving pictures, with sound where the model can. **Speech** is saying a text aloud: text in, sound out. **Transcription** is writing down what is said in a recording the client sends.
_Avoid_: "image model" for a chat model that reads pictures, "audio" or "voice" for speech, "speech" or "audio" for transcription

**Context length**:
How much text one request may use, prompt and answer together. It is per request, whatever the number of requests in parallel. On `llama-server` a load can have less than its name may have, until a request needs more. A load for images, video, speech or transcription has none.
_Avoid_: using it for an engine's total across parallel requests

**Supported context length**:
The context length that Berth chooses for a name when nobody has set one: the model's own, or the longest that the memory has room for when the model is loaded alone, or the engine's maximum, whichever is shortest. It is known only when the catalog says what the model was made for and how much memory a token takes. A length that somebody set is never changed.
_Avoid_: "maximum" alone; it refuses nothing

**Engine profile**:
The load settings for one model on one engine: context length, requests in parallel, whether drafting is on and with which draft, idle unload time, whether it is kept loaded, engine options. Kept in Berth, by a workload or as a model's default.

**Inventory**:
The catalog's list of every model Berth may serve, by alias: format, size, the context length the model was made for, dependencies, matching drafts and whether the files are on the serving tier. It holds no workloads. Berth keeps the last one it received.

**Serving tier**:
The catalog's storage location that engines read models from, on the inference host's own disk.

**Prepare**:
Berth asking the catalog to make one model's files ready on the serving tier, with its dependencies and the draft Berth names. The answer is the file paths, a "still preparing" with progress, or a refusal with a reason.

**Load**:
One artifact or registered model in memory on one engine with one set of load settings. Names that agree on all three share one load. Each request in it still gets the request settings of its own name.

**Codec**:
A file of its own that some speech models need to turn what they make into sound. It is loaded with the model and counts in its memory.
_Avoid_: "codec" for an audio format such as MP3

**Voice folder**:
The folder `voices` in Berth's data folder, for voice files and recordings of people whose voice a speech model on CrispASR copies. Berth lists names in it, and never opens, writes or deletes what is there.
_Avoid_: keeping recordings in the catalog or beside a model

**Engine option**:
An option of the engine's own, such as `cache-ram` of `llama-server`, that an engine profile gives by name with one value. On oMLX it is one of the settings oMLX saves for a model. Which can be given is up to the support profile of the engine type, or where it has none, all but a blocked list. Each is a load setting, or on oMLX a request setting.
_Avoid_: "argument", "flag"

**Support profile**:
The list, in Berth's code, of the options that can be set for one engine type, with the values each takes. Not an engine profile, which is a model's load settings.
_Avoid_: "profile" alone

**Custom option**:
An engine option from the custom options file, which only somebody with access to the host can write. It is in no support profile and wins over what is set in Berth. Berth does not support custom options.
_Avoid_: "engine option" alone for these; "advanced option"

**Program**:
What an engine instance is started from, such as `llama-server`, by a name that the host config gives it. An engine names one of these. Its path is never shown or edited in Berth.
_Avoid_: "command"

**Load setting**:
A setting in an engine profile that the engine is given when it loads the model, such as context length. Two profiles that differ in one need separate loads. Idle unload time, `keep_loaded` and request settings are not load settings.

**Request setting**:
An engine option of oMLX, such as `temperature`, that it can use for some requests to a loaded model and not for others, so names that differ only in these share a load. Which options are, is a fixed list. With a draft they are load settings, and also while oMLX cannot be given them for each request.
_Avoid_: "profile" alone for the set of them that Berth keeps in oMLX. That is an oMLX profile, and an engine profile is Berth's

**Prompt cache**:
What an engine keeps of prompts it has read, so that it need not read them again. In memory, or also on disk. The setting `prompt_cache` says what Splash keeps on disk.

**Loaded**:
A load that is in memory in an engine instance and able to answer at once.

**Hook**:
One of the four calls between Berth and the catalog: inventory and prepare (Berth asks), state and release (the catalog asks).

**Hold**:
Keeping a request's connection open while its model is made ready, loaded or busy, up to the hold limit.

**Queue**:
Requests for one load beyond the number its engine profile runs at once. They wait in arrival order, inside the hold. Memory is given in arrival order too, across the queues of all loads.

**Reservation**:
The inference host kept for one program for a while, such as one that times the models. The program names it in each request. Other new requests are refused meanwhile, and Berth loads nothing by itself. It is about requests, not about memory.
_Avoid_: "reserved" without saying whether the host or memory is

**Service manager**:
The operating system's own supervisor (launchd, systemd, a Windows service). It keeps Berth and each multi-model engine running.

**Memory budget**:
How much memory the loaded models may use together. All engines share it, except for the memory pools. A load starts with an estimate from its files, without what its engine reads from them only when it needs it, or the size its engine profile states, and counts more while its requests take more.

**Reserved memory**:
What Berth counts for a load, from the start of its engine instance until the model is gone: a fixed part, and above it what the context of its requests takes, as estimated and then measured. So it rises and falls. Every decision about room in the memory budget uses it.
_Avoid_: "used" for this in the UI

**Memory per token**:
What one more token of one request takes of an engine's memory. The catalog says it for a model and for a draft, or not at all. With it Berth estimates the context of a request before that goes to the engine.

**Measured memory**:
What a load, or a whole engine, really has in memory, as far as the system or the engine says. It is shown, and says how much of the reserved memory is still to be taken. What goes beyond the fixed part of the reserved memory is reserved too, except for images and video.

**Free memory**:
What the inference host can still give to programs, by its system, whoever uses the rest. On macOS Berth adds the file pages that no engine needs any more, as far as that is certain. When the host config says how much of it to keep, Berth holds a load back that would leave less, and after a wait evicts idle models for it. It also evicts idle ones when too little has been free for a while and nothing waits.
_Avoid_: "free" for the room left in the memory budget

**Memory pool**:
The fixed part of the memory budget given to one multi-model engine, reserved whether or not it is full. No other engine gets any of it, and the engine gets nothing outside it.

**Memory maximum**:
The most that one multi-model engine may take of the memory budget it shares with the other engines. Nothing is reserved for it. Such an engine has a memory pool or a memory maximum, never both.
_Avoid_: "pool" for this

**Resident**:
A mark in an engine profile: the model is loaded when Berth starts and is never unloaded for room or idleness.
_Avoid_: "pinned" (in the catalog that is a storage policy)

**Kept loaded when possible**:
A mark in an engine profile, `keep_loaded: when_possible`: the model is loaded when Berth starts and is not unloaded for idleness, but only in room that no other model needs. It is the last to be evicted, and comes back by itself once there is room again. It takes nothing from other models for good.
_Avoid_: "resident" for this, which is a promise; "pinned"

**Evict**:
To unload an idle model so another fits, or because the host has too little free memory. Least recently used first, and those that are kept loaded when possible after all others; never a resident model, never one with a request in flight.

**Drain**:
To stop giving a busy model new requests so that it becomes idle and can be evicted, unloaded or reloaded. Running requests finish; new ones queue. To make room it is done as soon as an earlier request needs that, and never to a resident model.

**Release**:
The catalog asking Berth to unload a model so its files can be replaced or removed. Berth refuses while the model is loading, while a request is in flight, for a resident model and while its engine does not answer.

**Measurement**:
One request of Berth's own that shows how fast a workload or model for chat answers, with its load settings on this inference host. It is no use of the model by a client.
_Avoid_: "benchmark"; "measured memory" is something else

**State**:
What Berth reports about itself: its workloads, models loaded and loading, engine instances, requests in flight, each model's last request time and how many requests each artifact has had.

**Event**:
Something that happened to a load or to a multi-model engine, such as an unload with its reason. State has the last 50, for the operator.
_Avoid_: "log" for that list; "event" for a request

**Recent requests**:
The requests that ended last, each with its token counts, its times and how it ended. Berth keeps them in memory only, for the operator.
_Avoid_: "log" or "events" for this list; "usage totals" are sums by hour, which are kept on disk

**Entry**:
One registered model, model default or workload: what an edit creates, changes or deletes. All entries together have one **version**, which an edit has to name.
_Avoid_: "revision" for this version; a revision is the catalog's

**Stored settings**:
The settings of the inference host that Berth keeps itself and that are edited while it runs, such as the memory budget, the model source, the engines and the address that clients use. An older host config's are taken over once. All of them together have one version, which is not that of the entries.
_Avoid_: "host config" for these; "load setting", which is of an engine profile

**Trial**:
The 5 minutes after a change of how Berth is reached. The change stays when somebody signs in with it, and is undone when nobody does.

**Management API**:
The JSON endpoints that show state, load or unload a model and edit workloads, model defaults and registered models. They need the admin key. Berth's web UI uses nothing else.

**Hosts view**:
A part of Berth's UI that would manage the Berths of other inference hosts through their management APIs. Not planned until there is a second inference host.

## The catalog's words

Terms that belong to the catalog and appear in these documents. ModelHarbor's own glossary defines them fully.

**Verified copy**:
A copy of an artifact's files on one storage tier whose checksums the catalog has confirmed.

**Ready tier**:
A storage tier, usually on a network share, that holds copies ready to be brought to the serving tier.

**Dependency**:
Another artifact a model needs to serve, such as a draft model, a vision projector, a per-layer embedding table or a codec. It is loaded with the model and is not served under its own name.

**Per-layer embedding table**:
A part of some GGUF models, also called an n-gram or engram table. In a **split build** it is a file of its own, and the model does not load without it.
_Avoid_: "shard" for that file

**Role**:
What a file is to the model it is loaded with: the model itself, a projector, a per-layer embedding table, a codec or a draft. Berth tells the catalog which roles it knows.

**Retired**, **removed**, **superseded**:
States in which the catalog will not serve an artifact: kept only on the archive, deleted from every tier, or replaced by a newer revision.

**Move request**:
A request to the catalog to bring an artifact to a tier. Prepare is one, made by the front door. The catalog's user decides whether such requests run at once or wait for approval.

**In-use guard**:
The catalog's rule that the files of a model that is loaded, or that a workload points to, are not removed or replaced.

**Idle rule**:
The catalog's rule that takes an unused model's files off the serving tier. It is separate from Berth's idle unload, which only frees memory.

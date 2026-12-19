# Berth

Berth is the front door for the inference engines on one inference host. Hostnames and addresses in this repo are examples (`*.example.lan`, `192.0.2.0/24`).

## Language

**Front door**:
The service a model request arrives at on the inference host. It picks the engine, makes the model ready, loads it and forwards the request. Berth is a front door.
_Avoid_: "gateway" (the LLM gateway sits in front of the front door), "proxy"

**Inference host**:
The machine that runs the engines. One front door per inference host.

**LLM gateway**:
The router clients use to reach every inference host and any cloud provider. It is a client of the front door.

**Catalog**:
The service that owns the model files and says what can be served. ModelHarbor is the catalog Berth is built against. Berth never touches a model file.

**Engine**:
One configured inference server on the inference host, such as oMLX or llama.cpp `llama-server`. A multi-model engine holds several loaded models in one engine instance; a one-model engine has one engine instance per loaded model.
_Avoid_: "engine" for one running process (that is an engine instance)

**Engine instance**:
One running process of an engine. Berth starts and stops the instances of a one-model engine. A multi-model engine's instance is kept running by the service manager, and Berth only loads and unloads models inside it.

**Artifact**:
One exact model in the catalog: a repository, commit, format and file list. The catalog names each by an **alias**.

**Workload**:
A stable name a client asks for, which the catalog maps to one artifact, an engine and an engine profile. Changing what a workload points to swaps the model without touching clients.
_Avoid_: "alias" for this; an alias names an artifact

**Engine profile**:
The load settings for one model on one engine: context length, requests in parallel, a draft model, idle unload time, the resident mark. Only named settings from a fixed list per engine kind.

**Inventory**:
The catalog's list of every name Berth may serve: workloads and aliases, each with its engine, engine profile, size and whether its files are on the serving tier. Berth keeps the last one it received.

**Serving tier**:
The catalog's storage location that engines read models from, on the inference host's own disk.

**Prepare**:
Berth asking the catalog to make one model's files ready on the serving tier, dependencies included. The answer is the file paths, a "still preparing" with progress, or a refusal with a reason.

**Loaded**:
A model in memory in an engine instance, able to answer at once.

**Hold**:
Keeping a request's connection open while its model is made ready, loaded or busy, up to the hold limit.

**Memory budget**:
How much memory the loaded models may use together. Each model's size comes from the inventory, multiplied by its engine's overhead factor.

**Memory pool**:
The fixed part of the memory budget given to one multi-model engine.

**Resident**:
A mark in an engine profile: the model stays loaded and is never unloaded for room or idleness.
_Avoid_: "pinned" (in the catalog that is a storage policy)

**Evict**:
To unload an idle model so another fits. Least recently used first; never a resident model, never one with a request in flight.

**Release**:
The catalog asking Berth to unload a model so its files can be replaced or removed. Berth refuses while a request is in flight and for a resident model.

**State**:
What Berth reports about itself: loaded models, engine instances, requests in flight and each model's last request time.

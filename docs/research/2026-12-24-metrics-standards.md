# Standards for Berth's metrics and usage totals (state as of 2026-12-24)

> Research report of 2026-12-24, written by a research agent from specifications, documentation, release notes and source. It was made before anything of issues [86](https://github.com/cmacnichol/Berth/issues/86) (client names), [87](https://github.com/cmacnichol/Berth/issues/87) (hourly totals) and [88](https://github.com/cmacnichol/Berth/issues/88) (`/metrics`) was built. Nothing in it was run: no Prometheus, no Grafana, no scrape and no `promtool`. What could not be confirmed is marked **Not confirmed** and listed in section 9. A conclusion of the report's own is marked "Inference".

Each fact links to its source. The date of each source is in the table at the end.

## 1. Recommendation

**Build issue 88 as proposed: metrics of Berth's own, named `berth_*`, in the Prometheus text format, collected from `/metrics`, made with `prometheus_client` and ordinary buckets.** Follow three sources, each for what it is good for:

| Take from | What | Why |
|---|---|---|
| Prometheus | Names, units, labels, the format | It is stable, and every tool that reads metrics expects it |
| OpenTelemetry's conventions for generative AI | What is measured, the split of the tokens, the bucket limits. **Not the names** | None is stable. In 2026 they moved to another repository, and many of the client's metrics got new names. The meanings change less |
| vLLM, LiteLLM and the others | The words people know, such as "time to first token" | No names are shared, but the ideas are, and dashboards are built on them |

**Keep the hourly totals of issue 87 in Berth's own API.** Prometheus is not made for exact totals, and says so itself (section 6).

What changes in issue 88 is small: three renames, one more label, three more buckets, and one or two more metrics if the owner wants them (section 7).

No convention covers what makes Berth a front door: loads, the memory budget, waiting for a model to load, and engines that are up or not. There Berth needs names of its own whatever it chooses for the rest.

## 2. Prometheus today

**Version.** 3.17.0 of 2026-12-11 is the newest ([release][prom-317]). Version 3.0 came on 2024-11-14 ([changelog][prom-changelog]). A minor version comes every 6 weeks and is then no longer repaired, except the long-term ones: 3.13 is supported until 2027-07-31 ([list][prom-lts], [rules][prom-cycle]).

**What 3.0 changed for a service that offers metrics:**

- **The `Content-Type` has to be right.** A scrape fails when it is missing or cannot be read, unless the job sets `fallback_scrape_protocol` ([migration][prom-migration]).
- **Names may hold any UTF-8 character** ([guide][prom-utf8]). The advice is still to keep to letters, digits and `_` ([data model][prom-model]).

### Names, units and labels

| Rule | Source | Issue 88 |
|---|---|---|
| One word in front, for the application | [naming][prom-naming] | `berth_`: follows it |
| Base units, in the plural, at the end: `_seconds`, `_bytes` | [naming][prom-naming] | Follows it |
| `_total` at the end of a counter, and nowhere else | [naming][prom-naming], checked by [`promtool`][promlint] | Follows it |
| Facts about the running program go in a metric like `foobar_build_info`, with the value 1 | [naming][prom-naming] | `berth_info`: rename |
| The sum over all labels of a metric has to mean something. Capacity and use are two metrics | [naming][prom-naming] | Follows it, with one metric each for capacity, reserved and measured |
| `<app>_up` says whether what is behind the exporter answers | [writing exporters][prom-exporters] | `berth_engine_up`: follows it |
| No `:` in a name. It is kept for recording rules | [writing exporters][prom-exporters], checked by [`promtool`][promlint] | Follows it. `llama-server`, vLLM, SGLang and `mlx-serve` do not |
| Fewer than 10 label combinations for most metrics, more for a handful, and another way above 100 | [instrumentation][prom-instr] | `berth_requests_total` and the tokens are that handful |
| No user IDs or other unbounded values in a label | [naming][prom-naming] | Follows it: `client` comes from the key file, and unknown model names add no series |
| Offer `0` for a series that is known to come | [instrumentation][prom-instr] | Missing: see below |
| Better one counter for all and one for the failed than a label that says which | [writing exporters][prom-exporters] | Departs from it: see below |

**The `outcome` label is right for Berth, with one addition.** The advice against it is about two values, where a ratio is easy to get wrong. Berth has four outcomes that do not overlap, and Prometheus' own examples label requests by status code too ([instrumentation][prom-instr]). But a query for the share of failed requests gives nothing, not 0, while there is no `failed` series. **When a combination is first seen, Berth should create all four outcomes at once, three of them at `0`.** `prometheus_client` does that when `labels()` is called ([source][pc-metrics]).

**How many series.** Inference, for ten models and five clients that each use all of them: about 200 for requests, 200 for tokens, 1,000 for the histograms and 50 for the rest. That is little for a Prometheus server. The clients multiply only counters, because the histograms have no `client` label. That choice in issue 88 is right.

### Formats

| Format | State | Prometheus 3.17 |
|---|---|---|
| Text 0.0.4 | In use since 2014 ([formats][prom-formats]) | Reads it. It is what it falls back to |
| Text 1.0.0 | The same with UTF-8 names ([formats][prom-formats]) | Reads it |
| OpenMetrics 1.0 | Published ([specification][om-1]) | Asks for it first ([configuration][prom-config]) |
| OpenMetrics 2.0 | Release candidate, marked experimental ([draft][om-2]) | Only with a feature flag ([flags][prom-flags]) |
| Protobuf | In use again. The only one that carries native histograms today ([formats][prom-formats]) | Asks for it first when native histograms are on |

The client says in `Accept` what it can read and the service chooses ([negotiation][prom-negotiation]). **A service that always sends text 0.0.4 is correct**, as issue 88 proposes. It loses only what OpenMetrics 1.0 adds, such as exemplars and `_created`, and Berth uses neither.

One trap in OpenMetrics 1.0: a counter's name counts without `_total` ([specification][om-1]). A gauge `berth_loads` beside the counter `berth_loads_total` would clash. The name `berth_model_loads` in issue 88 avoids that and should stay.

**`_created`.** OpenMetrics 1.0 adds such a series to each counter and histogram, and Prometheus uses it only with a feature flag ([flags][prom-flags]). Version 2.0 replaces it by a time in the same line ([migration guide][om-2-migration]). Turning it off is right.

### Histograms

- **Native histograms are stable since 3.8.0** (2025-11-28, [changelog][prom-changelog]). They need no list of buckets and take one series. A scrape job must still ask for them with `scrape_native_histograms`, which is off by default ([configuration][prom-config]).
- **Prometheus advises them where they can be had** ([histograms][prom-histograms]). `prometheus_client` cannot make them (section 5), so for Berth that is not now.
- **Prometheus can turn ordinary buckets into a native histogram itself**, with `convert_classic_histograms_to_nhcb` in the job ([configuration][prom-config]). Berth does nothing for that. The user gets one series instead of 21, and has to write queries another way: without `_bucket` and `le` ([histograms][prom-histograms]).
- **A changed list of buckets breaks the comparison with older data**, so the list is worth settling before the first release (section 7).

### Access

A scrape job can send a Bearer key from a file: `authorization` with `credentials_file` ([configuration][prom-config]). That fits `keys.monitoring_file`. The two files are not the same thing: Prometheus' file holds one key, Berth's may hold several, one per line.

An example of a job, for the configuration page:

```yaml
scrape_configs:
  - job_name: berth
    authorization:
      credentials_file: /etc/prometheus/berth.key   # one monitoring key
    static_configs:
      - targets: ["ai-01.example.lan:8080"]
```

## 3. OpenTelemetry

### The conventions for generative AI are not stable

| When | What happened |
|---|---|
| 2026-06-12 | They left the main conventions for a repository of their own. All `gen_ai` names in the old place are marked deprecated ([v1.42.0][semconv-142]) |
| 2026-11-21 | First release there, [v0.1.0][genai-010]. The client's metrics for tokens and durations got new names. The three for a server kept theirs |
| 2026-11-24 | The buckets of all durations changed again. Merged, not released ([pull request 655][genai-655]) |

**Every metric in it has the status "Development"** ([metrics][genai-metrics]). **Not confirmed:** when that ends. No plan or date was found.

### What they define for a server

All are histograms in seconds ([metrics in v0.1.0][genai-metrics], [metrics on the main branch][genai-main]):

| Metric | As it looks in Prometheus | Buckets on the main branch |
|---|---|---|
| `gen_ai.server.request.duration` | `gen_ai_server_request_duration_seconds` | 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60 |
| `gen_ai.server.time_to_first_token` | `gen_ai_server_time_to_first_token_seconds` | 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10 |
| `gen_ai.server.time_per_output_token` | `gen_ai_server_time_per_output_token_seconds` | 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1 |

The middle column is worked out from the [mapping rules][otel-prom]: a dot becomes `_`, the unit is written out, a unit in braces is dropped, and a counter gets `_total`.

- **Required attributes** are `gen_ai.operation.name` and `gen_ai.provider.name`. Others are the model asked for, the model that answered and, on an error, `error.type`.
- **Tokens** are counters of the client since v0.1.0: `gen_ai.client.inference.usage.input_tokens`, `…cache_read.input_tokens`, `…output_tokens` and two more ([token metrics][genai-tokens]). The input includes the cached part. **Issue 88 splits tokens the same way.** They also require a modality, such as text or image, or `unknown` ([v0.1.0][genai-010])
- **There is nothing for** queues, loads, memory or an engine's state. Proposals for some of it are open since March and October 2026 ([87][genai-87], [611][genai-611]).
- **There is no operation** for rerank or for making images.

### What it would cost to use these names now

- **Each rename breaks dashboards, alerts and the history.** The names for a server have been steady so far, those for tokens have not. Envoy AI Gateway 1.3.0 shows it: it was released three days before v0.1.0, and offers `gen_ai.client.token.usage`, which v0.1.0 took away ([source][envoy-genai]).
- **It still would not be the standard.** The same gateway had to make up operations for rerank and images, and labels for the backend and for the model first asked for ([source][envoy-genai]).
- **The provider is required and says nothing** on a host where every model is local.
- **The buckets end too early.** The highest is 60 seconds. A request to Berth may wait for the hold limit, 120 seconds by default, and then be answered for minutes.

### HTTP metrics

`http.server.request.duration` is stable ([HTTP metrics][semconv-http]). It does not fit: its buckets end at 10 seconds, and its status code says `200` for a stream that failed in the middle, which Berth counts as `failed`.

### Offer `/metrics`, or send?

- **Every serving program in section 4 that has metrics offers `/metrics`.** LiteLLM can also send, as an option ([LiteLLM][litellm]).
- **Prometheus can receive OpenTelemetry's protocol, but this is off by default**, because the server can run without any authentication ([guide][prom-otlp]).
- **OpenTelemetry sees it the other way.** Its Python pages call sending to that receiver the best practice for users of its SDK ([exporters][otel-py-exporters]).
- In Grafana Labs' survey for 2026, 59% use Prometheus in production and 41% OpenTelemetry ([survey][grafana-survey]). The company makes tools for both.

Inference: for a service on one host, `/metrics` is the usual choice. Whoever wants OpenTelemetry can have its Collector read `/metrics`.

## 4. What comparable software offers

| Program | Names | Requests now and waiting | Tokens | Times | Labels |
|---|---|---|---|---|---|
| [`llama-server`][llama-metrics], master of 2026-12-24, with `--metrics` | `llamacpp:` | `requests_processing`, `requests_deferred` | `prompt_tokens_total`, `tokens_predicted_total` | Sums only, no histogram | None, not even the model |
| [vLLM 0.35.0][vllm-loggers] | `vllm:` | `num_requests_running`, `num_requests_waiting` | `prompt_tokens_total`, `generation_tokens_total` | `time_to_first_token_seconds`, `inter_token_latency_seconds`, `request_queue_time_seconds`, `e2e_request_latency_seconds` | `model_name`, `engine`, `finished_reason` |
| [SGLang 1.0.1][sglang] | `sglang:` | `num_running_reqs`, `num_queue_reqs` | `prompt_tokens_total`, `generation_tokens_total`, `cached_tokens_total` | The same four, with `queue_time_seconds` | `model_name` and others |
| [`mlx-serve` 26.12.6][mlx-metrics], with `--metrics` | **vLLM's names**, and `mlx_serve:` for the rest | As vLLM | As vLLM | Time to first token, whole time, prefill, decode | None for the model |
| oMLX 0.8.9 | None. A [request for it][omlx-1357] was closed | | | | |
| [llama-swap 286][swap-perf] | `llamaswap_` | None | None | None | Only numbers about the host and its graphics cards |
| [LiteLLM 1.115.1][litellm] | `litellm_…_metric` | `in_flight_requests` | `input_tokens_metric`, `input_cached_tokens_metric`, `output_tokens_metric` | `llm_api_time_to_first_token_metric`, `request_total_latency_metric`, `overhead_latency_metric` | `requested_model`, `model`, `api_key_alias`, `team`, `user` and more |
| [Envoy AI Gateway 1.3.0][envoy-genai] | `gen_ai_` | None | `client_token_usage` | `server_time_to_first_token`, `server_time_per_output_token`, `server_request_duration` | The older OpenTelemetry attributes, and its own |
| **Berth, issue 88** | `berth_` | `requests_in_flight`, `requests_queued` | `input_tokens_total`, `cached_input_tokens_total`, `output_tokens_total` | `request_wait_seconds`, `first_output_seconds`, `request_duration_seconds` | `client`, `name`, `alias`, `engine`, `outcome` |

**There is a common set of ideas, not of names:** requests running, requests waiting, tokens in and out, time to first token, time per output token, whole time, and requests by how they ended. **Berth's proposal has all of them except the time per output token.** Most also show how full the engine's cache is, which is the engine's to say. The Kubernetes inference gateway asks a model server for running and waiting requests as gauges and leaves the names free ([protocol][gie]).

**vLLM's names are the nearest to a common standard.** `mlx-serve` offers them on purpose, so that dashboards for vLLM work with it ([source][mlx-metrics]). vLLM itself notes that its `:` goes against Prometheus' rule ([design][vllm-design]).

**What "time to first token" covers differs:**

| Program | Counted from |
|---|---|
| OpenTelemetry, vLLM | The request's arrival at the model server, its queue included |
| Envoy AI Gateway | The request's arrival at the gateway |
| LiteLLM | The call to the engine, for streamed answers only |
| Berth, issue 87 | The place in the load, for streamed answers only |

Berth's is the same as LiteLLM's. It is right for a front door: the time a model takes to load would hide how fast the engine is, and Berth has the wait as a metric of its own.

**Buckets** of the times, in seconds:

| Program | From | To | Limits |
|---|---|---|---|
| OpenTelemetry, main branch | 0.01 | 60 | 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60 |
| `mlx-serve` | 0.01 | 600 | The same, then 120, 300, 600 |
| LiteLLM | 0.005 | 600 | Near to it |
| vLLM, whole time | 0.3 | 7680 | A list of its own |
| SGLang, whole time | 0.1 | 2400 | A list of its own |
| Berth, issue 88 | 0.1 | 3600 | **From 0.1 to 60 the same as OpenTelemetry's**, then up to an hour |

**Who may read `/metrics`.** vLLM asks for no key there, even when one is set ([security][vllm-security]). `llama-server` asks for its key, and a change to stop that is open ([28915][llama-28915]). LiteLLM asks for a key by default since 1.85.0 ([LiteLLM][litellm]). A key of its own, as in issue 88, is stricter than most and works with Prometheus.

## 5. The Python side

| | [`prometheus_client`][pc-pypi] 0.27.0 | [OpenTelemetry SDK][otel-pypi] 1.46.2 |
|---|---|---|
| Released | 2026-12-15, the fourth release in 2026 | 2026-12-17 |
| License | Apache-2.0 and BSD-2-Clause | Apache-2.0 |
| New packages for Berth | **1**, with no dependencies | About a dozen to send metrics, `protobuf` and `requests` among them |
| `/metrics` | What it is for | A [package marked beta][otel-prom-pypi], which itself needs `prometheus_client` |
| Python | 3.10 or later | Not looked at further |

What matters for Berth:

- **A registry of its own** works, and leaves out the process and Python metrics ([source][pc-repo]). Those about the process need `/proc`, so on macOS there would be none anyway.
- **`disable_created_metrics()` acts on the whole process**, not on one registry ([source][pc-metrics]). For Berth that makes no difference.
- **Gauges are best built at each scrape**, by a collector that reads Berth's state. Then a model that is unloaded leaves no series behind, as issue 88 asks. The collector runs in the event loop and cannot wait for anything. So what takes time, such as measuring the memory of an engine instance, which Berth does in a thread (`launcher.py`), has to be done before it starts.
- **There is a handler for aiohttp** since 0.24.0. It chooses the format from `Accept` and checks no key. Berth can do without it: `generate_latest()` and its content type are enough for one format.
- **Native histograms cannot be made with it.** Requests for that are open since 2023 and 2025 ([918][pc-918], [1104][pc-1104]). Output in OpenMetrics 2.0 is experimental ([1244][pc-1244]).
- One maintainer is listed on PyPI. The project belongs to Prometheus.

Other packages for aiohttp have had no release since 2023 or earlier, so they were not looked at further.

## 6. Grafana, and where the hourly totals belong

**Version.** 13.4.1 of 2026-12-22 is the newest, and 13.0 came in April 2026 ([releases][grafana-releases]).

### A dashboard to share

- **There are three forms of the JSON today** ([JSON model][grafana-json]): V2, which Grafana 13 uses by itself, V1, and the older Classic. **The public catalogue takes Classic only.** Classic also works in Grafana 12, and newer versions convert it when they load it.
- **It needs a variable for the data source**, so that it works on another Grafana. vLLM's and llama-swap's examples do that ([vLLM][vllm-dash], [llama-swap][swap-dash]).
- **Both kinds of histogram work with `histogram_quantile`.** The Heatmap and Histogram panels show native ones directly, other panels need a function in the query ([Mimir's guide][mimir-native]).
- **Dashboards as code** are possible with Grafana's Foundation SDK, which has a Python version ([SDK][foundation]). For one dashboard, a JSON file is enough.
- **Recording rules and mixins** (dashboards, rules and alerts in one bundle) are made for many instances. The mixin project calls itself beta ([mixins][mixins]). Not worth it for one host. Whoever writes a recording rule finds the naming in [Prometheus' guide][prom-rules].

**Dashboards in the catalogue** on 2026-12-24: LiteLLM's [24055][dash-litellm] (about 11,700 downloads), vLLM's [23991][dash-vllm] (about 5,100), and one for `llama.cpp`, [25591][dash-llama] (about 1,100). A search for llama-swap found none. **None has loads, a memory budget or models that come and go**, so Berth would fit into none of them, whatever its names.

### Why the totals stay in Berth's API

- **Prometheus says it is the wrong tool when every request must be counted**, and gives billing as the example ([overview][prom-overview]).
- **`increase()` estimates.** It extends to the ends of the time asked for and can give fractions for whole numbers ([functions][prom-functions]).
- **The first request of a new combination is lost.** Inference: its series begins at 1, and there is no earlier value to compare with.
- **It keeps 15 days by default** ([storage][prom-storage]). Issue 87 keeps 400.
- **It counts nothing while it is not running**, and Berth's counters begin at 0 after each start.

So the two do different work. `/metrics` answers "how fast is it, and is something wrong?", and the API answers "how much did each client use last month?".

**Grafana can read the API too**, with the [Infinity data source][infinity] (Apache-2.0, 4.1.9 of 2026-12-08, Grafana 11.6 or later). It reads JSON, sends a Bearer key, and must be told which hosts it may call ([settings][infinity-config]). Issue 87's answer suits it: `rows` is a flat list and `start` is a time. Two things to look after:

- **Grafana writes times with a fraction**, such as `2020-07-13T20:19:09.254Z` ([variables][grafana-vars]). `from` and `to` have to accept that.
- **Grafana must hold a key for Berth**, and a monitoring key is the right one. Issue 88 already lets it read the totals.

## 7. Issue 88, metric by metric

| Metric, label or list | Verdict | Why |
|---|---|---|
| `berth_requests_total` | Keep | All requests are the sum over `outcome`. Create all four outcomes when a combination is first seen |
| `berth_input_tokens_total`, `berth_cached_input_tokens_total`, `berth_output_tokens_total` | Keep | The same split as OpenTelemetry's counters. The help text says that the cached ones are part of the input |
| `berth_requests_tokens_unknown_total` | Keep | Nobody else has it, and without it the token sums look complete when they are not |
| `berth_request_wait_seconds` | Keep | Nearest is vLLM's queue time. Berth's includes loading, so a name of its own is right |
| `berth_first_output_seconds` | **Rename** to `berth_time_to_first_token_seconds` | Everybody calls it that. The measurement stays. The help text says that it begins at the place in the load, without the wait, and is for streamed answers only |
| `berth_request_duration_seconds` | Keep | As in OpenTelemetry. The help text says: from arrival, `answered` requests only |
| `berth_time_per_output_token_seconds` | **Add**, if the owner agrees | The one common measure that is missing. It is how fast the text comes: (end − first output) / (output tokens − 1), for streamed answers with token counts and more than one token. It cannot be worked out from the other histograms, which cover other requests |
| `berth_requests_in_flight`, `berth_requests_queued` | Keep | The two gauges that every model server above with metrics has |
| `berth_model_loads` | Keep | Berth's own. Do not shorten it to `berth_loads` (section 2, "Formats") |
| `berth_loads_total`, `berth_unloads_total` | Keep | Berth's own, and a clear pair |
| `berth_load_duration_seconds` | Keep | Berth's own |
| `berth_memory_capacity_bytes`, `…reserved_bytes`, `…measured_bytes` | Keep | One metric for each, as the naming rules ask. Do not add an oMLX with a memory maximum as another `part`: it is inside `_shared` already, and the sum would count it twice |
| `berth_host_memory_available_bytes` | **Add**, if the owner agrees | With `memory.keep_free_gb`, free memory can hold a load back. Without this metric the reason for a long wait is not visible. The name follows `host_memory.available_bytes` in state |
| `berth_engine_up` | Keep | The usual form |
| `berth_info` | **Rename** to `berth_build_info` | Prometheus' own example for this. The catalog's `modelharbor_info` ([ModelHarbor 323](https://github.com/cmacnichol/ModelHarbor/issues/323)) should follow |
| Label `client` | Keep, only on counters | Bounded by the key file. LiteLLM has the same as `api_key_alias` |
| Label `name` | **Rename** to `requested_model` | In a dashboard with other programs, `name` says nothing. LiteLLM uses this word, and OpenTelemetry has `gen_ai.request.model` |
| Labels `alias`, `revision` | Keep | They join Berth's numbers with the catalog's. `alias` is the model that really answers |
| Labels `engine`, `phase`, `part`, `result`, `reason`, `outcome`, `version` | Keep | Few and fixed values. None is `job` or `instance`, which Prometheus sets itself |
| Label `task` | **Add** to the requests, the tokens and the request histograms | Issue 87 has it and 88 does not. Embeddings take milliseconds and chat takes minutes: one percentile over both means nothing. OpenTelemetry requires its counterpart. A model nearly always has one task, so there are hardly more series |
| The bucket list | **Extend** with 0.01, 0.025 and 0.05 | Then it is OpenTelemetry's list up to 60, with Berth's long end. Without them, all quick embeddings and reranks fall into the first bucket. One list for all durations stays simple |
| Buckets of the time per output token | OpenTelemetry's: 0.001 to 1 | The other list is too coarse for it |
| Text 0.0.4 only | Keep | Section 2, "Formats" |
| Own registry, no process metrics, no `_created` | Keep | Section 5 |
| Unknown values left out | Keep | `0` would be a false measurement. For counters of a known combination `0` is true, and is wanted |
| Nothing is dropped | | |

### Where to follow a standard, and where not

| | Follow |
|---|---|
| Names, units, labels, format | Prometheus, in full. One departure, `outcome`, with a reason |
| Meaning of the tokens and times, bucket limits | OpenTelemetry's conventions for generative AI, main branch of 2026-12-24 |
| Loads, memory budget, waiting, engines | Nothing fits. Berth's words from the glossary |

## 8. Alternatives not chosen

| Alternative | Why not |
|---|---|
| OpenTelemetry's names now | Not stable: the token metrics were renamed in November 2026, and more changes are merged. They cover tokens and three times, and nothing else Berth has. They can be added beside `berth_*` when they are stable |
| vLLM's names, as `mlx-serve` does | Ready dashboards would work. But Berth is not vLLM, the panels about its cache would stay empty, the `:` breaks Prometheus' rule, and nothing of Berth's own is in them |
| Sending with the OpenTelemetry SDK | About a dozen packages instead of one, and a receiver that is off by default |
| Native histograms | `prometheus_client` cannot make them. Prometheus can convert the ordinary ones |
| OpenMetrics, with the package's own handler | Nothing gained today. Decide again when OpenMetrics 2.0 is final |
| Hourly totals in Prometheus, with longer retention or recording rules | Estimates, gaps while it is off, and Berth would need a Prometheus to know its own usage |
| A text writer of Berth's own | Already turned down in issue 88, and nothing here speaks against that |

## 9. Not confirmed

- When the conventions for generative AI become stable.
- Whether `promtool check metrics` accepts Berth's answer. Its [rules][promlint] were read and the names follow them.
- The `gen_ai_*` names in Prometheus are worked out from the mapping rules. Only `gen_ai_client_token_usage` was seen in a program's documentation ([Envoy AI Gateway][envoy-docs]).
- The names of the Kubernetes inference gateway's own metrics. Its page was gone.
- That Grafana's Infinity data source reads issue 87's answer as it is. Its documentation says so for JSON in general.
- The estimate of the number of series, which counts no real host.

## 10. Questions for the owner

1. **Time per output token:** add it in the first version? Recommended: yes. It costs one histogram.
2. **`name` or `requested_model`:** if the label is renamed, the column and the `by` value in issue 87 should be too. Recommended: rename both while neither is built. The same goes for `first_output_s` there.
3. **The host's free memory:** a metric of Berth's, or leave it to whatever watches the host? Recommended: add it, because it explains why a load waits.
4. **A dashboard:** ship an example file with the first version, or later? Recommended: later, as Classic JSON with a data source variable, once the names have been used for a while.
5. **Which Prometheus and Grafana will read it?** With Prometheus 2, or Grafana before 13, nothing above changes, but the example job and dashboard should be tried with those versions.

## Sources

All were read on 2026-12-24. "Changed" is the last change of the page or file, "released" the date of the version read.

| Source | Date |
|---|---|
| Prometheus: [naming][prom-naming] | Changed 2026-01-27 |
| [instrumentation][prom-instr], [data model][prom-model] | Changed 2025-05-28 |
| [histograms][prom-histograms] | Changed 2026-08-13 |
| [recording rules][prom-rules] | Changed 2025-09-29 |
| [writing exporters][prom-exporters] | Changed 2026-10-29 |
| [formats][prom-formats] | Changed 2026-10-09 |
| [content negotiation][prom-negotiation] | Changed 2025-10-08 |
| [OpenMetrics 1.0][om-1] | Changed 2026-07-30 |
| [OpenMetrics 2.0][om-2], [its migration guide][om-2-migration] | Changed 2026-12-05 and 2026-10-28 |
| [UTF-8 guide][prom-utf8] | Changed 2025-08-04 |
| [OpenTelemetry guide][prom-otlp] | Changed 2026-04-01 |
| [overview][prom-overview] | Changed 2026-08-12 |
| [release cycle][prom-cycle], [long-term versions][prom-lts] | Changed 2026-09-23 and 2026-09-11 |
| [3.17.0][prom-317], [changelog][prom-changelog], [configuration][prom-config], [feature flags][prom-flags], [migration][prom-migration], [functions][prom-functions], [storage][prom-storage] | Released 2026-12-11 |
| [rules of `promtool`][promlint] | Main branch, 2026-12-24 |
| OpenTelemetry: [v1.42.0][semconv-142] | Released 2026-06-12 |
| [HTTP metrics][semconv-http] in v1.46.0 | Released 2026-12-14 |
| Generative AI [v0.1.0][genai-010], its [metrics][genai-metrics] and [token metrics][genai-tokens] | Released 2026-11-21 |
| [the same on the main branch][genai-main] | 2026-12-24 |
| [pull request 655][genai-655] | Merged 2026-11-24 |
| [issue 87][genai-87], [issue 611][genai-611] there | Opened 2026-03-22 and 2026-10-20, both open |
| [mapping to Prometheus][otel-prom] | Changed 2026-12-15 |
| [Python exporters][otel-py-exporters] | Changed 2026-01-14 |
| [`llama-server`][llama-metrics] | Changed 2026-12-24 |
| [llama.cpp 28915][llama-28915] | Opened 2026-09-14, open |
| vLLM 0.35.0: [source][vllm-loggers], [design][vllm-design], [security][vllm-security], [dashboards][vllm-dash] | Released 2026-12-08 |
| [SGLang 1.0.1][sglang] | Released 2026-12-22 |
| [`mlx-serve` 26.12.6][mlx-metrics] | Released 2026-12-18 |
| [oMLX 1357][omlx-1357] | Opened 2026-05-22, closed. Newest version 0.8.9 of 2026-12-23 |
| llama-swap 286: [source][swap-perf], [dashboard][swap-dash] | Released 2026-12-23 |
| [LiteLLM][litellm] | Changed 2026-12-24. The buckets are from the source of 1.115.1 |
| Envoy AI Gateway 1.3.0: [source][envoy-genai] | Released 2026-11-18 |
| its [documentation][envoy-docs] | Changed 2026-09-26 |
| [Kubernetes model server protocol][gie] | Changed 2026-04-07 |
| `prometheus_client`: [PyPI][pc-pypi], [repository][pc-repo], [metrics source][pc-metrics] | 0.27.0, released 2026-12-15 |
| its issues [918][pc-918], [1104][pc-1104], and [1244][pc-1244] | 2023, 2025-04-24 and 2026-12-15 |
| OpenTelemetry for Python: [SDK][otel-pypi], [Prometheus exporter][otel-prom-pypi] | Released 2026-12-17 |
| Grafana: [releases][grafana-releases] | 13.4.1, released 2026-12-22 |
| [JSON model][grafana-json], [variables][grafana-vars], [native histograms in Mimir][mimir-native], [Infinity][infinity], [its settings][infinity-config] | Current pages, read 2026-12-24 |
| [survey][grafana-survey] | 2026 |
| [Foundation SDK][foundation] | Changed 2026-02-18 |
| [mixins][mixins] | Changed 2022-11-30 |
| Catalogue: [24055][dash-litellm], [23991][dash-vllm], [25591][dash-llama] | Updated 2025-09-17, 2025-09-02 and 2026-07-25 |

[prom-317]: https://github.com/prometheus/prometheus/releases/tag/v3.17.0
[prom-changelog]: https://github.com/prometheus/prometheus/blob/v3.17.0/CHANGELOG.md
[prom-lts]: https://github.com/prometheus/docs/blob/main/docs-config.ts
[prom-cycle]: https://prometheus.io/docs/introduction/release-cycle/
[prom-migration]: https://prometheus.io/docs/prometheus/latest/migration/
[prom-utf8]: https://prometheus.io/docs/guides/utf8/
[prom-model]: https://prometheus.io/docs/concepts/data_model/
[prom-naming]: https://prometheus.io/docs/practices/naming/
[prom-instr]: https://prometheus.io/docs/practices/instrumentation/
[prom-histograms]: https://prometheus.io/docs/practices/histograms/
[prom-rules]: https://prometheus.io/docs/practices/rules/
[prom-exporters]: https://prometheus.io/docs/instrumenting/writing_exporters/
[prom-formats]: https://prometheus.io/docs/instrumenting/exposition_formats/
[prom-negotiation]: https://prometheus.io/docs/instrumenting/content_negotiation/
[prom-config]: https://prometheus.io/docs/prometheus/latest/configuration/configuration/
[prom-flags]: https://prometheus.io/docs/prometheus/latest/feature_flags/
[prom-functions]: https://prometheus.io/docs/prometheus/latest/querying/functions/#increase
[prom-storage]: https://prometheus.io/docs/prometheus/latest/storage/
[prom-overview]: https://prometheus.io/docs/introduction/overview/
[prom-otlp]: https://prometheus.io/docs/guides/opentelemetry/
[promlint]: https://github.com/prometheus/client_golang/tree/main/prometheus/testutil/promlint/validations
[om-1]: https://prometheus.io/docs/specs/om/open_metrics_spec/
[om-2]: https://prometheus.io/docs/specs/om/open_metrics_spec_2_0/
[om-2-migration]: https://prometheus.io/docs/guides/open_metrics_2_0_migration/
[semconv-142]: https://github.com/open-telemetry/semantic-conventions/releases/tag/v1.42.0
[semconv-http]: https://github.com/open-telemetry/semantic-conventions/blob/v1.46.0/docs/http/http-metrics.md
[genai-010]: https://github.com/open-telemetry/semantic-conventions-genai/releases/tag/v0.1.0
[genai-metrics]: https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/gen-ai-metrics.md
[genai-tokens]: https://github.com/open-telemetry/semantic-conventions-genai/blob/v0.1.0/docs/gen-ai/gen-ai-token-metrics.md
[genai-main]: https://github.com/open-telemetry/semantic-conventions-genai/tree/main/docs/gen-ai/registry/metrics
[genai-655]: https://github.com/open-telemetry/semantic-conventions-genai/pull/655
[genai-87]: https://github.com/open-telemetry/semantic-conventions-genai/issues/87
[genai-611]: https://github.com/open-telemetry/semantic-conventions-genai/issues/611
[otel-prom]: https://github.com/open-telemetry/opentelemetry-specification/blob/main/specification/compatibility/prometheus_and_openmetrics.md
[otel-py-exporters]: https://opentelemetry.io/docs/languages/python/exporters/
[otel-pypi]: https://pypi.org/project/opentelemetry-sdk/
[otel-prom-pypi]: https://pypi.org/project/opentelemetry-exporter-prometheus/
[llama-metrics]: https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md
[llama-28915]: https://github.com/ggml-org/llama.cpp/issues/28915
[vllm-loggers]: https://github.com/vllm-project/vllm/blob/v0.35.0/vllm/v1/metrics/loggers.py
[vllm-design]: https://github.com/vllm-project/vllm/blob/v0.35.0/docs/design/metrics.md
[vllm-security]: https://github.com/vllm-project/vllm/blob/v0.35.0/docs/usage/security.md
[vllm-dash]: https://github.com/vllm-project/vllm/tree/v0.35.0/examples/observability
[sglang]: https://github.com/sgl-project/sglang/blob/v1.0.1/python/sglang/srt/observability/metrics_collector.py
[mlx-metrics]: https://github.com/ddalcu/mlx-serve/blob/v26.12.6/src/host/metrics/metrics.zig
[omlx-1357]: https://github.com/jundot/omlx/issues/1357
[swap-perf]: https://github.com/mostlygeek/llama-swap/blob/v286/internal/server/perf.go
[swap-dash]: https://github.com/mostlygeek/llama-swap/blob/v286/docs/grafana/example-dashboard.json
[litellm]: https://docs.litellm.ai/docs/proxy/prometheus
[envoy-genai]: https://github.com/envoyproxy/ai-gateway/blob/v1.3.0/internal/metrics/genai.go
[envoy-docs]: https://github.com/envoyproxy/ai-gateway/blob/main/site/docs/capabilities/observability/metrics.md
[gie]: https://github.com/kubernetes-sigs/gateway-api-inference-extension/blob/main/docs/proposals/003-model-server-protocol/README.md
[pc-pypi]: https://pypi.org/project/prometheus-client/
[pc-repo]: https://github.com/prometheus/client_python/tree/v0.27.0
[pc-metrics]: https://github.com/prometheus/client_python/blob/v0.27.0/prometheus_client/metrics.py
[pc-918]: https://github.com/prometheus/client_python/issues/918
[pc-1104]: https://github.com/prometheus/client_python/issues/1104
[pc-1244]: https://github.com/prometheus/client_python/pull/1244
[grafana-releases]: https://github.com/grafana/grafana/releases
[grafana-json]: https://grafana.com/docs/grafana/latest/visualizations/dashboards/build-dashboards/view-dashboard-json-model/
[grafana-vars]: https://grafana.com/docs/grafana/latest/visualizations/dashboards/variables/add-template-variables/
[grafana-survey]: https://grafana.com/blog/observability-survey-OSS-open-standards-2026/
[mimir-native]: https://grafana.com/docs/mimir/latest/visualize/native-histograms/
[infinity]: https://grafana.com/docs/plugins/yesoreyeram-infinity-datasource/latest/
[infinity-config]: https://grafana.com/docs/plugins/yesoreyeram-infinity-datasource/latest/configure/
[foundation]: https://github.com/grafana/grafana-foundation-sdk
[mixins]: https://github.com/monitoring-mixins/docs
[dash-litellm]: https://grafana.com/grafana/dashboards/24055
[dash-vllm]: https://grafana.com/grafana/dashboards/23991
[dash-llama]: https://grafana.com/grafana/dashboards/25591

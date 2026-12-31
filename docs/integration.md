# Integration with ModelHarbor

How to link a Berth to a catalog. [ModelHarbor](https://github.com/cmacnichol/ModelHarbor) is the catalog Berth is built against. A catalog is optional: without one, register models in Berth and skip this page.

This page owns the order of the steps and Berth's side of them. ModelHarbor's side is in its guide, [Integration with Berth](https://github.com/cmacnichol/ModelHarbor/blob/main/docs/guides/berth.md), and the JSON of the calls in [hook-contract.md](hook-contract.md).

## What is connected

```
                        inference host
  clients ──> Berth <───── loopback ─────> ModelHarbor's host agent ──https──> ModelHarbor service
                │                                      │
                └──> engines ──read──> serving tier <──┘ writes
```

Berth and the agent talk over loopback, on the same host, with one shared token. Berth never talks to the ModelHarbor service, so the service can be on another machine.

| Call | Direction | Listens | What for |
|---|---|---|---|
| Inventory | Berth asks | The agent, `ready_listen` | Which models exist |
| Prepare | Berth asks | The agent, `ready_listen` | Make one model's files ready before a load |
| State | The agent asks | Berth, `hooks_listen` | What is loaded and what workloads point to, so those files are kept |
| Release | The agent asks | Berth, `hooks_listen` | Unload a model before its files change |

The addresses in the examples are `127.0.0.1:8770` for the agent and `127.0.0.1:8767` for Berth. Any two free loopback ports will do.

## Before you start

- ModelHarbor's service runs, and a host agent on the inference host maps the serving tier, is active and runs with `run --execute`. Without `--execute` the agent does not listen for Berth.
- Berth runs on the same host and you can sign in to its web UI ([configuration.md](configuration.md#set-up-a-new-berth)).
- Each engine's account can read the serving tier.

## Set it up

In this order. The last step is last on purpose: from the moment ModelHarbor lists Berth, it removes and replaces nothing on the serving tier until Berth answers.

| # | Where | Step |
|---|---|---|
| 1 | Berth, **Keys** page | Under Catalog, choose **Generate**, then **Copy**, and keep the page open for step 3. Or make one long random token elsewhere: printable ASCII, no spaces. It is used for these calls only, never as a client or admin key |
| 2 | ModelHarbor | Give the agent the token and `ready_listen`, and restart it ([its steps](https://github.com/cmacnichol/ModelHarbor/blob/main/docs/guides/berth.md#set-up-the-agent)) |
| 3 | Berth, **Keys** page | Save the token as the catalog's token. If the page was closed meanwhile, paste it |
| 4 | Berth, **Settings** page | **Address of the catalog**: `http://127.0.0.1:8770`, the agent's `ready_listen`. **Address for the catalog's calls**: `127.0.0.1:8767`. Choose the catalog as the model source. Save |
| 5 | Berth | Restart it: a change of the source counts only after that |
| 6 | ModelHarbor | Add the `berth` entry to the agent's engines, and restart the agent ([its steps](https://github.com/cmacnichol/ModelHarbor/blob/main/docs/guides/berth.md#add-berth-as-an-engine)) |

A new host can have the same in its host config for the first start: `models.source`, `catalog.url`, `catalog.token_file` and `hooks_listen`, as in [config/berth.first-start.example.yml](../config/berth.first-start.example.yml). Berth [takes these over once](configuration.md#settings-that-berth-keeps), and after that the web UI is where they are changed.

A Berth that had the local source keeps its workloads. Read what a [change of source](configuration.md#the-catalog-source) does to them before step 4.

## Check the link

| Check | Expected |
|---|---|
| Berth's **State** page | No **Catalog** notice. One appears only when the catalog does not answer, with the reason. In `GET /api/v1/state`, `catalog.answers` is `true` and `inventory_at` is recent |
| Berth's **Models** page | The catalog's models |
| ModelHarbor's **Engines** page | The `berth` entry is reachable, its report time advances, and it shows Berth's workloads |
| A request for a model that is on the serving tier | An answer |
| A request for a model that is not | Held while ModelHarbor copies it, or ended with `503` and the reason. The move shows on ModelHarbor's **Transfers** page |

To see only that both sides listen, call each without the token. Both answer `401`:

```sh
curl -i http://127.0.0.1:8770/v1/inventory
curl -i http://127.0.0.1:8767/v1/state
```

## Serving a model from the catalog

1. In ModelHarbor, download the model and have a verified copy on the serving tier, or on a tier ModelHarbor can copy it from.
2. Make sure an engine takes it: the engine type set to **Allowed** in ModelHarbor, or a default engine for its format on Berth's Settings page, or the engine named in a workload ([design.md](design.md#which-engine)).
3. Clients can ask for the model by its alias. To give them a name that stays when the model is changed, make a workload that points to it.

The setting **Front door** under ModelHarbor's requester modes decides whether a copy that prepare asks for runs at once or waits for approval.

## Engines that the agent also reads

Keep ModelHarbor's own entry for an engine that Berth sends requests to, and give it `front_door:` with the name of the `berth` entry. For oMLX this is required: without it ModelHarbor has oMLX rescan too, which can unload a model Berth is using ([configuration.md](configuration.md#setting-up-omlx)). An engine that Berth does not send to gets no `front_door`.

## When it does not work

| What you see | Cause |
|---|---|
| Berth's notice or log: the catalog does not answer | The agent is stopped, runs without `--execute`, has no `ready_listen`, or **Address of the catalog** names another port |
| The catalog answers `401` | The two tokens differ |
| The catalog answers `404` | The agent has no token, so it has the hooks turned off |
| The catalog answers `502` | The agent cannot reach the ModelHarbor service. Berth goes on with the last list of models |
| Berth logs that a call to the catalog's hooks was refused | The agent's token differs, or it has an old one |
| ModelHarbor's Engines page: `berth` not reachable | Berth is stopped, or the entry's `url` is not Berth's **Address for the catalog's calls** |
| A model is not in Berth | It has no verified copy that may be on the serving tier, or ModelHarbor leaves it out; its Library says why ([front door hooks](https://github.com/cmacnichol/ModelHarbor/blob/main/docs/host-agent.md#front-door-hooks)) |

## Changing or removing the link

- **A new token:** set it on Berth's Keys page, where **Generate** makes one, and in the agent's `agent.env`, then restart the agent. Until both have it, neither can ask the other, and loaded models go on answering.
- **Another address:** `catalog.url` and `hooks_listen` count at once in Berth. Change the agent's `ready_listen` or the entry's `url` to match.
- **Removing Berth:** take the `berth` entry, and every `front_door:` that names it, out of the agent's config and restart it. While the entry is there and Berth does not answer, ModelHarbor changes no file on the serving tier.

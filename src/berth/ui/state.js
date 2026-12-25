// The State page: the memory budget as a quay with the loads moored along it, then each load.

import { call } from "./api.js";
import { h, list } from "./dom.js";
import { clock, count, measuredAt, size, sized, tokens } from "./words.js";

export const PHASES = {
  preparing: "Waiting for its files",
  waiting: "Waiting to be loaded",
  loading: "Loading",
  loaded: "Loaded",
  unknown: "Not known",
  unloading: "Unloading",
};

const title = (load) =>
  load.names.length ? load.names.join(", ") : `${load.alias} (no name uses this load now)`;

export function statePage({ host, state, entries }, act) {
  // The catalog lists every model it has. Those that no workload uses are on the Models page only.
  const kinds = host.model_source === "catalog" ? ["workloads"] : ["workloads", "models"];
  const unavailable = kinds.flatMap((kind) =>
    Object.entries(entries[kind])
      .filter(([, entry]) => entry.reasons.length)
      .map(([name, entry]) => ({ kind, name, ...entry })),
  );
  const nothing = !Object.keys(entries.models).length;
  return [
    h("h1", { tabindex: "-1" }, "State"),
    entries.problems.length > 0 &&
      h("section", { class: "notice bad" }, h("h2", null, "This host"), list(entries.problems)),
    state.catalog && !state.catalog.answers && catalogNotice(state.catalog),
    state.engines.map(engineNotice),
    gpuLimitNotice(state.host_memory),
    state.memory.map((room) => quay(room, state)),
    state.memory_maxima.map(sharing),
    hostMemory(state.host_memory),
    h("h2", null, "Loads"),
    state.loads.length
      ? h("ul", { class: "rows" }, state.loads.map((load) => loadRow(load, state.engines, act)))
      : h(
          "p",
          { class: "empty" },
          nothing && host.model_source === "catalog"
            ? "The catalog lists no models."
            : nothing
            ? ["Berth has no models yet. ", h("a", { id: "add", href: "#/models/new" }, "Register a model")]
            : "Nothing is loaded. A model loads when a request asks for it, or with Load under Workloads or Models.",
        ),
    Object.keys(state.failed).length > 0 && [
      h("h2", null, "Failed at the last load"),
      h("p", { class: "hint" }, "The next request tries again, and so does Load under Workloads or Models."),
      h(
        "ul",
        { class: "rows" },
        Object.entries(state.failed).map(([name, reason]) =>
          h("li", null, h("h3", null, name), h("p", { class: "reason" }, reason)),
        ),
      ),
    ],
    unavailable.length > 0 && [
      h("h2", null, "Unavailable"),
      h(
        "ul",
        { class: "rows" },
        unavailable.map((one) =>
          h(
            "li",
            null,
            h(
              "h3",
              null,
              h("a", { id: `${one.kind}-${one.name}`, href: `#/${one.kind}/edit/${encodeURIComponent(one.name)}` }, one.name),
              " ",
              h("span", { class: "kind" }, one.kind === "workloads" ? "workload" : "model"),
            ),
            one.reasons.map((reason) => h("p", { class: "reason" }, reason)),
            one.served && h("p", { class: "hint" }, "It still answers while it is loaded."),
          ),
        ),
      ),
    ],
    versions(host.berth_version, state.engine_versions),
  ];
}

// Both versions of an engine side by side, without a judgement: they can have different forms.
function versions(berth, engines) {
  const from = ({ version, commit, date }) =>
    `${version ? `${version} (commit ${commit})` : `commit ${commit}`}, ${date}`;
  const row = (name, version, list) =>
    h("tr", null, h("th", { scope: "row" }, name), h("td", null, version), h("td", null, list));
  return h(
    "section",
    null,
    h("h2", null, "Versions"),
    h(
      "table",
      null,
      h(
        "thead",
        null,
        h("tr", null, ["Program", "Version", "Blocked options read from"].map((text) => h("th", { scope: "col" }, text))),
      ),
      h(
        "tbody",
        null,
        row("Berth", berth, ""),
        engines.map((one) => row(one.name, one.version ?? "Not known", from(one.blocked_options_from))),
      ),
    ),
    h(
      "p",
      { class: "hint" },
      "An engine that Berth starts itself says its version when it loads a model. Berth refuses some options of each engine, and which ones was read from the version in the last column: a newer engine can have more.",
    ),
  );
}

function catalogNotice(catalog) {
  return h(
    "section",
    { class: "notice attention" },
    h("h2", null, "Catalog"),
    h("p", { class: "reason" }, catalog.problem),
    h(
      "p",
      { class: "hint" },
      catalog.inventory_at
        ? "Loaded models go on answering. Others load if their files were on the serving tier in the last list of models."
        : "Berth has no list of its models yet, so nothing can be loaded.",
    ),
  );
}

// Only for an engine whose process is not Berth's, and only when something is wrong with it.
function engineNotice(engine) {
  if (!engine.waits_for && !engine.problems.length) return null;
  return h(
    "section",
    { class: engine.waits_for ? "notice bad" : "notice attention" },
    h("h2", null, `Engine ${engine.name}`),
    engine.waits_for && [
      h("p", { class: "reason" }, engine.waits_for),
      h(
        "p",
        { class: "hint" },
        engine.answers
          ? "Until this is over, only loaded models answer. A model that Berth did not load is unloaded once nobody uses it."
          : "Requests for its models wait up to the hold limit.",
      ),
    ],
    engine.others.length > 0 && [
      h("p", null, "Models there that Berth did not load:"),
      list(engine.others.map(other)),
    ],
    engine.problems.length > 0 && list(engine.problems),
  );
}

// Only on a Mac whose GPU may not use all of the memory budget. The text is that of `berth check`.
function gpuLimitNotice({ gpu_limit_warning: warning }) {
  if (warning === null) return null;
  return h("section", { class: "notice attention" }, h("h2", null, "GPU limit"), h("p", null, warning));
}

const other = ({ model, measured_bytes: bytes }) =>
  `${model}, ${bytes === null ? "size not known" : size(bytes)}`;

function quay(room, state) {
  const pools = state.memory.filter((one) => one.engine !== null).map((one) => one.engine);
  const here = state.loads.filter(
    (load) =>
      !["preparing", "waiting"].includes(load.phase) &&
      (room.engine === null ? !pools.includes(load.engine) : load.engine === room.engine),
  );
  const free = Math.max(0, room.capacity_bytes - room.used_bytes);
  const name = room.engine === null ? "Memory budget" : `Memory pool of ${room.engine}`;
  const hulls = here.map((load) => {
    const hull = h(
      "span",
      { class: `hull ${load.phase}${load.draining ? " draining" : ""}` },
      h("span", null, load.names[0] ?? load.alias),
    );
    hull.style.width = `${(100 * load.size_bytes) / room.capacity_bytes}%`;
    return hull;
  });
  return h(
    "section",
    { class: "quay" },
    h("h2", null, name),
    h(
      "p",
      null,
      h("strong", null, size(room.used_bytes)),
      ` of ${size(room.capacity_bytes)} reserved, ${size(free)} left`,
    ),
    (room.engine !== null || here.length > 0) && h("p", null, measuredIn(room)),
    room.measured_bytes > room.capacity_bytes &&
      h(
        "p",
        { class: "attention" },
        room.engine === null
          ? moreThanBudget(state.memory_maxima)
          : `That is more than its pool. Raise memory_pool_gb in the host config, or have ${room.engine} keep less in its caches.`,
      ),
    h("div", { class: "water", "aria-hidden": "true" }, hulls), // The rows below say the same.
  );
}

function moreThanBudget(maxima) {
  const text = "That is more than there is for these models. Their memory sizes are too low";
  const caches = maxima.map((one) => one.engine).join(" and ");
  return caches ? `${text}, or ${caches} keeps too much in its caches.` : `${text}.`;
}

// An engine that shares the budget. Its loads are in the quay of the budget.
function sharing({ engine, ...one }) {
  const most = size(one.max_bytes);
  return [
    h(
      "p",
      null,
      h("strong", null, `${engine}: ${size(one.used_bytes)}`),
      ` reserved, of the ${most} that it may take of the memory budget. ${measuredIn({ engine, ...one })}`,
    ),
    one.counts_in_full &&
      h(
        "p",
        { class: "attention" },
        `${engine} may have models in memory that Berth did not load. Until Berth knows that it has none, all ${most} count, and other engines load models only beside that.`,
      ),
    one.measured_bytes > one.max_bytes &&
      h(
        "p",
        { class: "attention" },
        `${engine} takes more than that, and the budget does not count it. Have ${engine} keep less in its caches, or leave room for them: lower memory.budget_gb or set memory.keep_free_gb in the host config.`,
      ),
  ];
}

// The whole host, other programs included: what the budget cannot say.
function hostMemory({ total_bytes: total, available_bytes: free, keep_free_bytes: keep }) {
  if (free === null) {
    return h("p", { class: "hint" }, "The system does not say how much memory of this host is free.");
  }
  const rule =
    keep === null
      ? " Berth goes by the budget alone."
      : ` No model is loaded that would leave less than ${size(keep)}.`;
  return h(
    "p",
    null,
    h("strong", null, size(free)),
    ` of ${size(total)} free on this host now.`,
    h("span", { class: "hint" }, rule),
  );
}

function measuredIn({ engine, measured_bytes: bytes }) {
  if (bytes === null) return "What is really in memory is not known now.";
  return engine === null
    ? `Measured: ${size(bytes)} now.`
    : `Measured: ${size(bytes)} now, the whole of ${engine} with its caches.`;
}

function loadRow(load, engines, act) {
  const id = (what) => `${what}-${load.id}`;
  const button = (what, label, look) =>
    h(
      "button",
      {
        type: "button",
        id: id(what),
        class: look,
        "data-next": id("load"),
        "aria-label": `${label} ${load.names[0] ?? load.alias}`,
        onclick: () => act(load, what),
      },
      label,
    );
  const byHand = load.draining === "unload" || load.draining === "reload";
  // While its engine is away Berth takes these too, and carries them out once it is back.
  const mayAct = ["loaded", "unknown"].includes(load.phase);
  const canAct = mayAct && !byHand;
  const hasEngine = !["preparing", "waiting"].includes(load.phase);
  return h(
    "li",
    null,
    h(
      "h3",
      { id: id("load"), tabindex: "-1" },
      title(load),
      load.resident && [" ", h("span", { class: "kind" }, "resident")],
    ),
    h(
      "dl",
      { class: "facts" },
      fact("Phase", PHASES[load.phase]),
      fact("Model", load.draft ? `${load.alias} with draft ${load.draft}` : load.alias),
      fact("Engine", load.engine),
      fact("Reserved memory", sized(load)),
      hasEngine && fact("Measured memory", load.measured ? measuredAt(load.measured) : "Not known"),
      fact("In flight", String(load.in_flight)),
      fact("Queued", String(load.queued)),
      fact("Last request", load.last_request_at ? clock(load.last_request_at) : "None yet"),
    ),
    load.preparing && h("p", { class: "attention" }, prepares(load.preparing)),
    load.waits_for && h("p", null, `Not loaded yet: ${load.waits_for}.`),
    load.phase === "unknown" && h("p", { class: "attention" }, cannotTell(load, engines)),
    load.draining && h("p", { class: "attention" }, waitsFor(load)),
    load.measured?.bytes > load.size_bytes &&
      h(
        "p",
        { class: "attention" },
        `It takes more memory than Berth reserves for it. Set its memory size to more than ${size(load.measured.bytes)}.`,
      ),
    load.context_cut_to &&
      h(
        "p",
        { class: "attention" },
        `The engine gives each request ${tokens(load.context_cut_to)}, not the ${tokens(load.context_length)} of the profile. Longer requests fail.`,
      ),
    load.outdated &&
      h(
        "p",
        { class: "attention" },
        `${load.alias} has moved to other files. This load still has the earlier ones.`,
      ),
    (mayAct || load.by_command) &&
      h(
        "p",
        { class: "actions" },
        canAct && load.names.length > 0 && button("reload", "Reload", load.outdated ? "main" : ""),
        canAct && button("unload", "Unload", ""),
        byHand && button("cancel", `Cancel ${load.draining}`, ""),
        load.by_command && button("cancel", "Cancel load", ""), // only while it is not started yet
      ),
  );
}

const fact = (name, value) => h("div", null, h("dt", null, name), h("dd", null, value));

function prepares({ done_bytes: done, total_bytes: total, problem }) {
  if (problem) return `Its files are not ready: ${problem}.`;
  if (total === null) return "Berth has asked the catalog for its files.";
  return `The catalog copies its files: ${size(done)} of ${size(total)}.`;
}

function cannotTell(load, engines) {
  const engine = engines.find((one) => one.name === load.engine);
  const then = load.draining ? "" : " An unload or reload waits until the engine is back.";
  return `Berth had loaded it and cannot tell whether it is still in memory: ${engine.waits_for}.${then}`;
}

function waitsFor(load) {
  const what = {
    unload: "Unloads",
    reload: "Reloads",
    room: "Unloads for another model",
  }[load.draining];
  const away = load.phase === "unknown";
  if (!away && (load.phase !== "loaded" || !load.in_flight)) return `${what} now.`;
  const waits = [
    away && "the engine is back",
    load.in_flight > 0 &&
      `${count(load.in_flight, "running request")} ${load.in_flight === 1 ? "has" : "have"} ended`,
  ];
  return `${what} once ${waits.filter(Boolean).join(" and ")}. New requests queue.`;
}

export const actOn = (load, what) => call("POST", `loads/${load.id}/${what}`);

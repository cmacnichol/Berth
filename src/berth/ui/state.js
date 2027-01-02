// The State page: the memory budget as a quay with the loads moored along it, then each load.

import { call } from "./api.js";
import { ask, h, list, records } from "./dom.js";
import { clock, count, dated, exactly, KEPT, measuredAt, precisely, roughly, sentence, size, sized, speed, tokens } from "./words.js";

export const PHASES = {
  preparing: "Waiting for its files",
  waiting: "Waiting to be loaded",
  loading: "Loading",
  loaded: "Loaded",
  unknown: "Not known",
  unloading: "Unloading",
};

// The same for a load that is not in memory yet, with how long it has been so.
const SO_FAR = {
  preparing: (time) => `Waiting for its files for ${time}`,
  waiting: (time) => `Waiting for ${time} to be loaded`,
  loading: (time) => `Loading for ${time}`,
};

const title = (load) =>
  load.names.length ? load.names.join(", ") : `${load.alias} (no name uses this load now)`;

export function statePage({ host, state, entries, requests }, act, endReservation) {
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
    state.reservation && reservationNotice(state.reservation, endReservation),
    state.catalog && !state.catalog.answers && catalogNotice(state.catalog),
    state.engines.map(engineNotice),
    gpuLimitNotice(state.host_memory),
    notGivenBackNotice(state.host_memory),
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
    state.not_loaded.length > 0 && notLoaded(state.not_loaded),
    recentRequests(requests),
    Object.keys(state.failed).length > 0 && [
      h("h2", null, "Failed at the last load"),
      h("p", { class: "hint" }, "The next request tries again, and so does Load under Workloads or Models."),
      h(
        "ul",
        { class: "rows" },
        Object.entries(state.failed).map(([name, reason]) =>
          h(
            "li",
            null,
            h("h3", null, name),
            h("p", { class: "reason" }, reason),
            h("p", { class: "hint" }, `Failed at ${dated(state.failed_at[name])}`),
          ),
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
    h("h2", null, "Recent events"),
    state.events.length > 0
      ? [
          h("p", { class: "hint" }, "The latest ones, newest first. The same event again counts up in its line. Berth forgets them when it ends."),
          h("ul", { class: "events" }, state.events.map(eventLine)),
        ]
      : h("p", { class: "empty" }, "None since Berth started."),
  ];
}

// Models that are to be kept loaded when possible, and are not now.
function notLoaded(models) {
  return [
    h("h2", null, "Not loaded now"),
    h("p", { class: "hint" }, "These are kept loaded when possible. Berth unloads nothing to load one of them again, unless a request asks for it."),
    h(
      "ul",
      { class: "rows" },
      models.map((one) =>
        h(
          "li",
          null,
          h("h3", null, title(one)),
          h("p", null, `${one.alias} on ${one.engine}, ${sized(one)}`),
          h("p", null, sentence(one.reason)),
        ),
      ),
    ),
  ];
}

export const RECENT = 10;

const OUTCOMES = { answered: "Answered", failed: "Failed", refused: "Refused", left: "Client left" };

// `requests` is null until they have been read.
function recentRequests(requests) {
  return h(
    "section",
    null,
    h("h2", null, "Recent requests"),
    h(
      "p",
      { class: "hint" },
      `The last ${RECENT} that ended, newest first. Berth forgets them when it ends. A count is not known when the engine did not say it, and images, video, speech and transcription have none.`,
    ),
    requests &&
      (requests.length > 0
        ? records(
            ["Ended", "Client", "Requested model", "Engine", "Outcome", "Took", "Input tokens", "Cached tokens", "Output tokens"],
            requests.map(requestRecord),
          )
        : h("p", { class: "empty" }, "None since Berth started.")),
  );
}

function requestRecord(one) {
  const known = (number) => (number === null ? "Not known" : number.toLocaleString("en"));
  return [
    dated(one.ended_at),
    one.client,
    one.requested_model,
    one.engine ?? "Not known",
    OUTCOMES[one.outcome] ?? one.outcome,
    precisely(one.total_s),
    known(one.input_tokens),
    known(one.cached_tokens),
    known(one.output_tokens),
  ];
}

function versions(berth, engines) {
  const missing = { asking: "Not known yet", not_said: "The program did not say" };
  const row = (name, version) => h("tr", null, h("th", { scope: "row" }, name), h("td", null, version));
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
        h("tr", null, ["Program", "Version"].map((text) => h("th", { scope: "col" }, text))),
      ),
      h(
        "tbody",
        null,
        row("Berth", berth),
        engines.map((one) => row(one.name, one.version ?? missing[one.version_missing])),
      ),
    ),
  );
}

function reservationNotice({ for: holder, until }, end) {
  return h(
    "section",
    { class: "notice attention" },
    h("h2", null, "The host is reserved"),
    h("p", null, `It is reserved for ${holder} until ${clock(until)}, or longer if that is renewed.`),
    h(
      "p",
      { class: "hint" },
      "Other new requests are refused meanwhile. Berth loads the models that are kept loaded, and those to be reloaded, once it is over.",
    ),
    h(
      "p",
      { class: "actions" },
      h("button", { type: "button", id: "end-reservation", onclick: () => end(holder) }, "End reservation"),
    ),
  );
}

// Every line has the same elements. So an event that counts up, or that pushes the oldest one out,
// changes only words. Nothing here takes the focus, and nothing is read out by itself.
function eventLine({ at, times, since, engine, text }) {
  return h(
    "li",
    null,
    h("span", { class: "hint" }, dated(at)),
    " ",
    h("span", null, text),
    " ",
    h("span", { class: "hint" }, engine),
    " ",
    h("span", { class: "hint" }, times > 1 ? `${count(times, "time")} since ${dated(since)}` : ""),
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

const SHORT_OF_MEMORY = {
  soft: "It is short of memory (soft): it lets no new requests begin and unloads idle models.",
  hard: "It is short of memory (hard): it lets no new requests begin, unloads idle models and can also abort requests.",
};

// Only for an engine whose process is not Berth's, and only when something is wrong with it.
function engineNotice(engine) {
  if (!engine.waits_for && !engine.problems.length && !engine.memory_pressure) return null;
  return h(
    "section",
    { class: engine.waits_for || engine.memory_pressure === "hard" ? "notice bad" : "notice attention" },
    h("h2", null, `Engine ${engine.name}`),
    engine.memory_pressure && h("p", { class: "reason" }, SHORT_OF_MEMORY[engine.memory_pressure]),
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

// Only on a Mac, when the GPU limit calls for a warning. The text is that of `berth check`.
function gpuLimitNotice({ gpu_limit_warning: warning }) {
  if (warning === null) return null;
  return h("section", { class: "notice attention" }, h("h2", null, "GPU limit"), h("p", null, warning));
}

// Only on a Mac, until Berth is started again.
function notGivenBackNotice({ not_given_back_warning: warning }) {
  if (warning === null) return null;
  return h("section", { class: "notice attention" }, h("h2", null, "Memory did not come back"), h("p", null, warning));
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
  const over = room.used_bytes - room.capacity_bytes; // after the budget was lowered
  const whole = Math.max(room.capacity_bytes, room.used_bytes);
  const left = over > 0 ? `${size(over)} too much, until models in use are idle` : `${size(-over)} left`;
  const name = room.engine === null ? "Memory budget" : `Memory pool of ${room.engine}`;
  const hulls = here.map((load) => {
    const hull = h(
      "span",
      { class: `hull ${load.phase}${load.draining ? " draining" : ""}` },
      h("span", null, load.names[0] ?? load.alias),
    );
    hull.style.width = `${(100 * load.size_bytes) / whole}%`;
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
      ` of ${size(room.capacity_bytes)} reserved, ${left}`,
    ),
    (room.engine !== null || here.length > 0) && h("p", null, measuredIn(room)),
    room.measured_bytes > room.capacity_bytes &&
      h(
        "p",
        { class: "attention" },
        room.engine === null
          ? moreThanBudget(state.memory_maxima)
          : `That is more than its pool. Raise its memory pool on the Engines page, or have ${room.engine} keep less in its caches.`,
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
        `${engine} takes more than that, and the budget does not count it. Have ${engine} keep less in its caches, or leave room for them: lower the memory budget or set the free memory to keep on the Settings page.`,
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
      KEPT[load.keep_loaded] && [" ", h("span", { class: "kind" }, KEPT[load.keep_loaded])],
    ),
    h(
      "dl",
      { class: "facts" },
      fact("Phase", SO_FAR[load.phase]?.(roughly(load.times[`${load.phase}_s`])) ?? PHASES[load.phase]),
      load.phase === "loaded" && fact("Loading took", exactly(load.times.loading_s)),
      fact("Model", load.draft ? `${load.alias} with draft ${load.draft}` : load.alias),
      fact("Engine", load.engine),
      fact("Reserved memory", reserved(load)),
      load.prompt_cache && fact("Prompt cache on disk", cacheOf(load.prompt_cache)),
      hasEngine && load.context_now !== null && fact("Context length", contextOf(load)),
      hasEngine && fact("Measured memory", load.measured ? measuredAt(load.measured) : "Not known"),
      fact("In flight", String(load.in_flight)),
      fact("Queued", String(load.queued)),
      load.output_tokens_per_s !== null && fact("Output tokens/s", speed(load.output_tokens_per_s)),
      fact("Last request", load.last_request_at ? clock(load.last_request_at) : "None yet"),
      load.phase === "loaded" && !load.draining && fact("Idle unload", idleUnload(load), "idle"),
    ),
    (mayAct || load.in_flight > 0) && running(load, act),
    load.preparing && h("p", { class: "attention" }, prepares(load.preparing)),
    load.waits_for && h("p", null, `${load.phase === "loaded" ? "Requests wait" : "Not loaded yet"}: ${load.waits_for}.`),
    load.phase === "unknown" && h("p", { class: "attention" }, cannotTell(load, engines)),
    load.draining && h("p", { class: "attention" }, waitsFor(load)),
    // For the others Berth reserves what was measured, a moment later.
    ["images", "video"].includes(load.task) &&
      load.measured?.bytes > load.size_bytes &&
      h(
        "p",
        { class: "attention" },
        `It takes more memory than Berth reserves for it. Set its memory size to more than ${size(load.measured.bytes)}.`,
      ),
    load.prompt_cache?.off_reason &&
      h(
        "p",
        { class: "attention" },
        `The engine keeps no prompt cache on disk: ${load.prompt_cache.off_reason}`,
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

const contextOf = ({ context_now: now, context_length: most, context_cut_to: cut }) =>
  most > now && !cut ? `${tokens(now)} for each request now, at most ${tokens(most)}` : `${tokens(now)} for each request`;

// Always there for a loaded one, so that the page does not jump each time a request comes or ends.
const reserved = (load) =>
  load.context_bytes > 0 ? `${sized(load)}, ${size(load.context_bytes)} of it for requests` : sized(load);

function cacheOf({ setting, used_bytes: used, limit_bytes: limit, persistent, off_reason: off }) {
  if (setting === "off" || off) return "Off";
  const kept =
    setting === "session"
      ? "While loaded"
      : persistent === false
        ? "Not kept after it stops"
        : "Kept on disk, with prompts and replies unencrypted";
  return used === null || limit === null ? kept : `${kept}: ${size(used)} of ${size(limit)}`;
}

function idleUnload({ keep_loaded: keep, unloads_in_s: left }) {
  if (keep === "always") return "Never, it is resident";
  if (keep === "when_possible") return "No, only when its memory is needed";
  return left === null ? "Not while it is busy" : `In ${roughly(left)} without a request`;
}

// One line for each request, and one when there is none: the page then jumps less when they come and
// go.
function running({ id, running_requests: requests, names, alias }, act) {
  if (!requests.length) return h("p", { class: "hint" }, "No request is running.");
  const label = `Running requests of ${names[0] ?? alias}`;
  const lines = requests.map((one) => requestLine(one, `load-${id}`, act));
  return h("ul", { class: "requests", "aria-label": label }, lines);
}

// The focus goes to the element `next` when the button has gone.
function requestLine(request, next, act) {
  const { id, name, endpoint, age_s: age, last_output_s: last, client_left: left, stopped, measurement } = request;
  const gone = measurement ? "It has ended" : "Its client has left";
  const noClient = (stopped && "Stopped by hand") || (left && gone);
  return h(
    "li",
    null,
    h("strong", null, name),
    " ",
    h("span", null, measurement ? "Berth measures it" : endpoint),
    " ",
    h("span", null, `Running for ${roughly(age)}`),
    " ",
    noClient
      ? h("span", { class: "attention" }, `${noClient}. The engine may still work on it`)
      : h("span", null, last === null ? NO_OUTPUT : `Last output ${roughly(last)} ago`),
    " ",
    h("span", { class: "hint" }, `ID ${id}`), // as in the log
    " ",
    !noClient &&
      h(
        "button",
        {
          type: "button",
          id: `stop-${id}`,
          "data-next": next,
          "aria-label": `Stop request ${id} for ${name}`,
          onclick: () => stop(id, name, measurement, act),
        },
        "Stop",
      ),
  );
}

async function stop(id, name, measurement, act) {
  const agreed = await ask({
    title: `Stop request ${id} for ${name}?`,
    body: h(
      "p",
      null,
      measurement
        ? "It is Berth's own, and the measurement ends without a result. Other requests go on."
        : "Its client gets an error, or an answer that breaks off. Other requests go on.",
    ),
    yes: "Stop the request",
    no: "Let it run",
    danger: true,
  });
  if (agreed) act({ id }, "stop");
}

// Which of the two it is Berth cannot tell: it reads nothing but the model's name in a request.
const NO_OUTPUT = "No output yet, or not streamed";

const fact = (name, value, look) => h("div", { class: look }, h("dt", null, name), h("dd", null, value));

function prepares({ done_bytes: done, total_bytes: total, problem }) {
  if (problem) return `Its files are not ready: ${problem}.`;
  if (total === null) return "Berth has asked the catalog for its files.";
  return `The catalog makes its files ready: ${size(done)} of ${size(total)}.`;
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

// `what` is done to a load, except `stop`, which is for a request.
export const actOn = ({ id }, what) =>
  call("POST", `${what === "stop" ? "requests" : "loads"}/${id}/${what}`);

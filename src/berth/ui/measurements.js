// The Measurements page: the one that runs, and the last result of each name in one table.

import { call } from "./api.js";
import { h } from "./dom.js";
import { PHASES } from "./state.js";
import { count, dated, precisely, roughly, sentence, size, speed } from "./words.js";

const UNKNOWN = "Not known";

export function measurementsPage({ state }, act) {
  const { running, results, failed } = state.measurements;
  return [
    h("h1", { tabindex: "-1" }, "Measurements"),
    h(
      "p",
      { class: "lead" },
      "How fast a workload or model answers one request, with its settings on this host. Measure is beside each name for chat, under Workloads and Models. One is measured at a time.",
    ),
    running && now(running, state.loads, act),
    failed.length > 0 && [
      h("h2", null, "Without a result"),
      h("p", { class: "hint" }, "The last measurement of these names. An earlier result stays in the table."),
      h("ul", { class: "rows" }, failed.map(failure)),
    ],
    h("h2", null, "Results"),
    results.length > 0
      ? table(results)
      : h("p", { class: "empty" }, "None since Berth started."),
    results.length > 0 && meaning(),
  ];
}

function now({ id, name, age_s: age }, loads, act) {
  return h(
    "section",
    { class: "notice good" },
    h("h2", null, `Measuring ${name}`),
    h("p", null, `Running for ${roughly(age)}. ${stage(id, name, loads)}`),
    h(
      "p",
      { class: "actions" },
      h(
        "button",
        {
          type: "button",
          id: `cancel-${id}`,
          "aria-label": `Cancel the measurement of ${name}`,
          onclick: () => act({ id }, "cancel", cancelIt),
        },
        "Cancel",
      ),
    ),
  );
}

const cancelIt = ({ id }) => call("POST", `measurements/${id}/cancel`);

// Its request has the measurement's ID once it has a place in a load.
function stage(id, name, loads) {
  if (loads.some((load) => load.running_requests.some((one) => one.id === id))) return "The model answers.";
  const load = loads.find((one) => one.names.includes(name) && one.phase !== "unloading");
  if (!load) return "It waits for its load.";
  if (load.waits_for) return `Not loaded yet: ${load.waits_for}.`;
  return load.phase === "loaded" ? "It waits in the queue of its load." : `Its load: ${PHASES[load.phase]}.`;
}

const failure = ({ name, at, reason }) =>
  h(
    "li",
    null,
    h("h3", null, name),
    h("p", { class: "reason" }, sentence(reason)),
    h("p", { class: "hint" }, `Ended at ${dated(at)}`),
  );

// Each column with what it shows of a result: a value, and what belongs to it in a line below.
const COLUMNS = {
  Engine: (one) => [one.engine],
  Draft: (one) => [one.draft ?? "None"],
  "Context length": (one) => [one.context_length?.toLocaleString("en") ?? UNKNOWN],
  "Load time": (one) => [
    one.was_loaded ? "Was loaded already" : one.loading_s === null ? UNKNOWN : precisely(one.loading_s),
  ],
  "Time to first token": (one) => [one.first_token_s === null ? UNKNOWN : precisely(one.first_token_s)],
  "Prompt tokens/s": (one) => perSecond(one.prompt_tokens_per_s, one.prompt_tokens, one.cached_tokens),
  "Answer tokens/s": (one) => perSecond(one.answer_tokens_per_s, one.answer_tokens),
  Memory: (one) => [
    one.measured ? size(one.measured.bytes) : UNKNOWN,
    `${one.measured?.when === "load" ? "when it was loaded, " : ""}${size(one.size_bytes)} reserved`,
  ],
  Measured: (one) => [dated(one.at)],
};

const perSecond = (value, tokens, cached) => [
  value === null ? UNKNOWN : speed(value),
  tokens === null ? "" : `${count(tokens, "token")}${cached ? `, ${cached} from its cache` : ""}`,
];

// The roles are there because the narrow layout is made of blocks, and a browser then no longer
// takes the elements for a table. Its style shows `data-label` in place of the header.
function table(results) {
  return h(
    "table",
    { class: "speeds", role: "table" },
    h(
      "thead",
      { role: "rowgroup" },
      h(
        "tr",
        { role: "row" },
        ["Name", ...Object.keys(COLUMNS)].map((text) => h("th", { scope: "col", role: "columnheader" }, text)),
      ),
    ),
    h("tbody", { role: "rowgroup" }, results.map(row)),
  );
}

function row(one) {
  return h(
    "tr",
    { role: "row" },
    h(
      "th",
      { scope: "row", role: "rowheader" },
      one.name,
      one.alias !== one.name && h("span", { class: "hint" }, one.alias),
      disturbed(one.other_work),
    ),
    Object.entries(COLUMNS).map(([label, shows]) => {
      const [value, more] = shows(one);
      return h("td", { role: "cell", "data-label": label }, value, more && h("span", { class: "hint" }, more));
    }),
  );
}

function disturbed({ in_load: load, on_host: host }) {
  const what = [load && "its load had other requests", host && "other models were at work"];
  const said = what.filter(Boolean).join(", and ");
  return said && h("span", { class: "attention" }, sentence(`${said} meanwhile`));
}

const meaning = () => [
  h("h2", null, "What the values say"),
  h(
    "dl",
    { class: "effects" },
    [
      ["Load time", "From the start on the engine until it could answer, without the wait for files or room."],
      ["Time to first token", "From sending the request, once it had its place in the load, to the first output, thinking included. The first answer after a load can take longer."],
      ["Prompt tokens/s", "The tokens of the prompt that the engine had to read, over that time."],
      ["Answer tokens/s", "The tokens after the first one, until the last. A draft makes some texts faster than others."],
      ["Memory", "The most that was measured while the model answered."],
      [UNKNOWN, "The engine did not say how many tokens there were, or cannot be measured, or the answer was too short."],
    ].map(([name, text]) => [h("dt", null, name), h("dd", null, text)]),
  ),
  h(
    "p",
    { class: "hint" },
    "The prompt is the same text each time, about 1,000 tokens, after a number that is new each time, so that no cache shortens it. The answer has 256 tokens at most and is thrown away. For the same request a client on this host sees the same speed of the answer to within 5 %, and its first token to within 50 ms, or 5 % when that is more. The speed of the prompt is worked out from that time, so it can differ more when the prompt is read in less than a second. A client elsewhere adds its network. The next measurement can still differ: models choose their words by chance, and Berth does not see what other programs do meanwhile. The results are forgotten when Berth ends.",
  ),
];

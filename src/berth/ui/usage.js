// The Usage page: the totals of requests and tokens that Berth keeps, over a time that is chosen.

import { call } from "./api.js";
import { h, records } from "./dom.js";
import { count, dated } from "./words.js";

const HOUR = 3600 * 1000;
const RANGES = {
  day: { label: "Last 24 hours", ms: 24 * HOUR },
  week: { label: "Last 7 days", ms: 7 * 24 * HOUR },
  month: { label: "Last 30 days", ms: 30 * 24 * HOUR },
  year: { label: "Last 12 months", ms: 365 * 24 * HOUR },
};
const STEPS = { hour: "Hour", day: "Day", month: "Month" };
const APART = {
  client: "Client",
  requested_model: "Requested model",
  alias: "Alias",
  engine: "Engine",
  task: "Task",
};
const OUTCOMES = { answered: "answered", failed: "failed", refused: "refused", left: "left by the client" };
const SHOWN = 500; // rows, so that the page stays quick. The sums are of all of them.

export const USAGE_CHOICE = { range: "week", step: "day", by: [] };

// What Berth answers, with what was asked. A question that it refuses has its reason in place of
// rows.
export async function readUsage({ range, step, by }) {
  const query = { from: new Date(Date.now() - RANGES[range].ms).toISOString(), step };
  if (by.length) query.by = by.join(",");
  const asked = { step, by };
  try {
    return { asked, ...(await call("GET", "usage", { query })) };
  } catch (error) {
    if (error.status !== 400) throw error;
    return { asked, problem: error.message };
  }
}

export function usagePage({ usage, usageChoice }, choose) {
  return [
    h("h1", { tabindex: "-1" }, "Usage"),
    h(
      "p",
      { class: "lead" },
      "How many requests there were and how many tokens they had, as the engines counted them. Cached tokens are part of the input.",
    ),
    choices(usageChoice, choose),
    usage ? found(usage) : h("p", { class: "empty" }, "Reading the totals."),
  ];
}

function choices({ range, step, by }, choose) {
  const select = (id, label, options, value, name) =>
    h(
      "div",
      { class: "field" },
      h("label", { for: id }, label),
      h(
        "select",
        { id, value, onchange: (event) => choose({ [name]: event.target.value }) },
        options.map(([one, text]) => h("option", { value: one }, text)),
      ),
    );
  // In the order of APART, whatever the order of the clicks.
  const tick = (event) => {
    const boxes = event.target.closest("fieldset").querySelectorAll("input:checked");
    choose({ by: [...boxes].map((box) => box.name) });
  };
  return h(
    "div",
    { id: "usage-choices", class: "choices", "data-keep": true },
    select("usage-range", "Time", Object.entries(RANGES).map(([name, one]) => [name, one.label]), range, "range"),
    select("usage-step", "Step", Object.entries(STEPS), step, "step"),
    h(
      "fieldset",
      { class: "ticks" },
      h("legend", null, "Keep apart"),
      Object.entries(APART).map(([name, text]) =>
        h(
          "label",
          null,
          h("input", { type: "checkbox", id: `usage-by-${name}`, name, checked: by.includes(name), onchange: tick }),
          text,
        ),
      ),
    ),
  );
}

function found({ asked, state, since, rows, problem }) {
  if (problem) return h("p", { class: "notice bad" }, problem);
  if (state === "off") {
    return h(
      "p",
      { class: "notice attention" },
      "Berth keeps no usage totals: the days to keep them are set to 0 on the Settings page.",
    );
  }
  return h(
    "section",
    null,
    state === "not_written" &&
      h(
        "p",
        { class: "notice attention" },
        "The totals cannot be written to disk now, so the newest are only in memory, and older ones may be missing here. Berth's log says why.",
      ),
    rows.length === 0
      ? h("p", { class: "empty" }, "No requests in this time.")
      : [h("h2", null, "In this time"), sums(rows), h("h2", null, `By ${STEPS[asked.step].toLowerCase()}`), table(asked, rows)],
    h(
      "p",
      { class: "hint" },
      asked.step === "hour" ? "Hours are shown in your time. " : "Days and months are in UTC. ",
      since ? `The totals go back to ${dated(since)}.` : "",
    ),
  );
}

const number = (value) => value.toLocaleString("en");

const requestsOf = (row) => Object.keys(OUTCOMES).reduce((all, one) => all + row[one], 0);

const ended = (row) =>
  Object.entries(OUTCOMES)
    .filter(([name]) => row[name] > 0)
    .map(([name, text]) => `${number(row[name])} ${text}`)
    .join(", ");

function sums(rows) {
  const names = ["input_tokens", "cached_tokens", "output_tokens", "tokens_unknown", ...Object.keys(OUTCOMES)];
  const sum = Object.fromEntries(names.map((name) => [name, rows.reduce((all, row) => all + row[name], 0)]));
  const fact = (name, value, more) =>
    h("div", null, h("dt", null, name), h("dd", null, value, more && h("span", { class: "hint" }, ` ${more}`)));
  return [
    h(
      "dl",
      { class: "facts" },
      fact("Input tokens", number(sum.input_tokens)),
      fact("Cached tokens", number(sum.cached_tokens)),
      fact("Output tokens", number(sum.output_tokens)),
      fact("Requests", number(requestsOf(sum)), ended(sum)),
      fact("Counts not known", count(sum.tokens_unknown, "request")),
    ),
    sum.tokens_unknown > 0 &&
      h(
        "p",
        { class: "attention" },
        `The token sums leave out ${count(sum.tokens_unknown, "request")} whose answer gave no counts.`,
      ),
  ];
}

// Newest first. An hour is a moment, which reads in the browser's time; a day or a month is one of
// UTC.
function table({ step, by }, rows) {
  const start = (row) => (step === "hour" ? dated(row.start) : row.start.slice(0, step === "day" ? 10 : 7));
  const columns = ["Start", ...by.map((name) => APART[name]), "Input tokens", "Cached tokens", "Output tokens", "Requests", "Counts not known"];
  const record = (row) => [
    h("span", { class: "date" }, start(row)),
    ...by.map((name) => row[name] ?? "Not known"),
    number(row.input_tokens),
    number(row.cached_tokens),
    number(row.output_tokens),
    [number(requestsOf(row)), h("span", { class: "hint" }, ended(row))],
    number(row.tokens_unknown),
  ];
  return [
    records(columns, rows.slice(-SHOWN).reverse().map(record)),
    rows.length > SHOWN &&
      h("p", { class: "hint" }, `The newest ${SHOWN} of ${number(rows.length)} rows. Choose a larger step or a shorter time to see the others.`),
  ];
}

// The settings that Berth keeps itself.

import { edit, field, problem, stalePanel } from "./entries.js";
import { h, list, show } from "./dom.js";

const FIELDS = [
  ["Memory", [
    ["memory.budget_gb", "Memory budget", "GB that the loaded models may use together, on all engines. When it is lowered, idle models are unloaded until the rest fits. A resident model and one with a running request stay.", { required: true }],
    ["memory.keep_free_gb", "Free memory to keep", "GB of the host's memory that loading a model must leave free, whoever uses the rest. Left empty, Berth goes by the budget alone.", {}],
  ]],
  ["Requests", [
    ["hold_s", "Hold limit", "Seconds that a request waits for its model before it is refused. It counts for requests that come after the change.", { required: true }],
    ["drain_after_s", "Wait before draining", "Seconds that a request waits for room before a busy model gets no new requests. At the hold limit or above, that is never done.", { required: true }],
  ]],
];
const LEVELS = { info: "info: loads, and requests that failed", debug: "debug: every request too" };

const LISTED = [
  ["model_list.hide_without_workload", "Models without a workload", "When they are hidden, clients see workload names only: also the alias of a model that a workload uses is left out."],
  ["model_list.hide_unservable", "Names that cannot be served", "Workloads and models that Berth cannot serve, such as one whose files are missing. A model that is only unloaded can be served."],
];

const flat = ({ memory, model_list: listed, ...rest }) => ({
  ...rest,
  "memory.budget_gb": memory?.budget_gb,
  "memory.keep_free_gb": memory?.keep_free_gb,
  "model_list.hide_without_workload": listed.hide_without_workload,
  "model_list.hide_unservable": listed.hide_unservable,
});

function given(form) {
  const hidden = (name) => form.elements[name].value === "true";
  const number = (name) => (form.elements[name].value.trim() === "" ? null : Number(form.elements[name].value));
  return {
    memory: { budget_gb: number("memory.budget_gb"), keep_free_gb: number("memory.keep_free_gb") },
    hold_s: number("hold_s"),
    drain_after_s: number("drain_after_s"),
    log_level: form.elements.log_level.value,
    model_list: {
      hide_without_workload: hidden("model_list.hide_without_workload"),
      hide_unservable: hidden("model_list.hide_unservable"),
    },
  };
}

export function settingsPage(context) {
  let opened = context.store.settings;
  const values = flat(opened.settings);
  const trouble = h("div");

  const control = (name, more) =>
    h("input", { id: name, name, type: "number", step: "any", min: 0, value: values[name], "aria-describedby": `${name}-hint`, ...more });
  const choice = (name, options) =>
    h(
      "select",
      { id: name, name, value: String(values[name]), "aria-describedby": `${name}-hint` },
      Object.entries(options).map(([value, label]) => h("option", { value }, label)),
    );

  const send = async (event) => {
    event?.preventDefault();
    show(trouble);
    try {
      const saved = await edit("PUT", "settings", { version: opened.version, body: given(form), yes: "Save anyway" });
      if (saved) context.settingsSaved(saved, "Saved the settings. They count from now on.");
    } catch (error) {
      const stale = error.code === "stale_version";
      const now = stale ? error.data.settings : null;
      const panel = stale
        ? stalePanel({
            was: opened.settings,
            now: now.settings,
            what: "page",
            keep: () => {
              opened = now;
              send();
            },
            discard: () => context.settingsSaved(now, "These are the current settings."),
          })
        : problem(error);
      show(trouble, panel);
      panel.focus();
    }
  };
  const form = h(
    "form",
    { onsubmit: send },
    h(
      "div",
      { class: "fields" },
      FIELDS.map(([title, fields]) => [
        h("h2", null, title),
        fields.map(([name, label, hint, more]) => field(name, label, control(name, more), hint)),
      ]),
      h("h2", null, "Model list"),
      h("p", { class: "hint" }, "What clients see when they ask for the list of models. A hidden name still answers, and the pages here show every model."),
      LISTED.map(([name, label, hint]) =>
        field(name, label, choice(name, { false: "Listed", true: "Hidden" }), hint),
      ),
      h("h2", null, "Log"),
      field("log_level", "Log level", choice("log_level", LEVELS), "What Berth writes to its log. No level has a prompt, an answer or a key."),
    ),
    trouble,
    h("p", { class: "actions" }, h("button", { type: "submit", class: "main" }, "Save")),
  );
  return [
    h("h1", { tabindex: "-1" }, "Settings"),
    opened.problems.length > 0 &&
      h("div", { class: "notice bad" }, h("p", null, "These settings cannot be used. Save this page to replace them:"), list(opened.problems)),
    h("p", null, "A change counts at once, without a restart. All other settings are in the host config."),
    form,
  ];
}

// The settings that Berth keeps itself.

import { edit, field, problem, stalePanel } from "./entries.js";
import { h, list, show } from "./dom.js";

const engineOf = (format) => `models.default_engine.${format}`;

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

const SOURCES = { local: "Local: models that are registered here", catalog: "Catalog: the models it lists" };

const CATALOG = [
  ["catalog.url", "Address of the catalog", "The loopback URL, with the port, where the catalog's agent answers on this host. Berth sends the catalog's token there. The token is on the Keys page.", {}],
  ["hooks_listen", "Address for the catalog's calls", "A loopback address and port, such as 127.0.0.1:8767, where the catalog reads what Berth uses and asks for a release. Change it in the catalog's agent too.", {}],
  ["catalog.inventory_poll_s", "Time between inventories", "Seconds until Berth asks the catalog again which models there are.", { type: "number", step: "any", min: 0, required: true }],
];

const flat = ({ memory, model_list: listed, models, catalog, engines, ...rest }) => ({
  ...rest,
  "models.source": models.source,
  "models.folders": models.folders.join("\n"),
  ...Object.fromEntries(Object.entries(models.default_engine).map(([format, engine]) => [engineOf(format), engine])),
  "catalog.url": catalog.url,
  "catalog.inventory_poll_s": catalog.inventory_poll_s,
  "memory.budget_gb": memory?.budget_gb,
  "memory.keep_free_gb": memory?.keep_free_gb,
  "model_list.hide_without_workload": listed.hide_without_workload,
  "model_list.hide_unservable": listed.hide_unservable,
});

function given(form, formats, engines) {
  const text = (name) => form.elements[name].value.trim();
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
    models: {
      source: form.elements["models.source"].value,
      folders: text("models.folders").split("\n").map((one) => one.trim()).filter(Boolean),
      default_engine: Object.fromEntries(
        formats.map((format) => [format, form.elements[engineOf(format)].value]).filter(([, engine]) => engine),
      ),
    },
    catalog: { url: text("catalog.url") || null, inventory_poll_s: number("catalog.inventory_poll_s") },
    hooks_listen: text("hooks_listen") || null,
    engines, // they have a page of their own
  };
}

export function settingsPage(context) {
  let opened = context.store.settings;
  const values = flat(opened.settings);
  const trouble = h("div");
  const { engines, model_source: running } = context.store.host;
  const formats = [...new Set(engines.flatMap((engine) => engine.formats))].sort();

  const control = (name, more) =>
    h("input", { id: name, name, type: "number", step: "any", min: 0, value: values[name], "aria-describedby": `${name}-hint`, ...more });
  const choice = (name, options) =>
    h(
      "select",
      { id: name, name, value: String(values[name]), "aria-describedby": `${name}-hint` },
      Object.entries(options).map(([value, label]) => h("option", { value }, label)),
    );

  const engineChoice = (format) => {
    const able = engines.filter((engine) => engine.formats.includes(format)).map(({ name }) => name);
    const name = engineOf(format);
    values[name] ??= "";
    return field(
      name,
      `Default engine for ${format}`,
      choice(name, { "": "None", ...Object.fromEntries(able.map((one) => [one, one])) }),
      `For models in the ${format} format when the workload, the default of the model and the catalog name no engine.`,
    );
  };
  const line = (name, more) => control(name, { type: "text", step: null, min: null, autocomplete: "off", spellcheck: "false", ...more });

  const send = async (event) => {
    event?.preventDefault();
    show(trouble);
    try {
      const saved = await edit("PUT", "settings", { version: opened.version, body: given(form, formats, opened.settings.engines), yes: "Save anyway" });
      if (saved) {
        const later = saved.after_restart.length > 0;
        context.settingsSaved(saved, `Saved the settings. They count from now on${later ? ", but for the source of the models" : ""}.`);
      }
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
      h("h2", null, "Models"),
      field("models.source", "Source of the models", choice("models.source", SOURCES), "A change counts after Berth is restarted."),
      field(
        "models.folders",
        "Model folders",
        h("textarea", { id: "models.folders", name: "models.folders", rows: 3, spellcheck: "false", autocapitalize: "off", autocomplete: "off", "aria-describedby": "models.folders-hint" }, values["models.folders"]),
        "One full path in each line. Berth looks for the files of registered models in these folders only. The catalog source does not use them.",
      ),
      formats.map(engineChoice),
      h("h2", null, "Catalog"),
      h("p", { class: "hint" }, "Needed with the catalog as the source, and not used with the local one."),
      CATALOG.map(([name, label, hint, more]) => field(name, label, line(name, more), hint)),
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
      h("div", { class: "notice bad" }, h("p", null, "These settings cannot be used. Saving this page replaces them, and leaves out an engine that is named here:"), list(opened.problems)),
    opened.after_restart.length > 0 &&
      h("div", { class: "notice attention" }, h("p", null, `The source of the models changes when Berth is restarted. Until then Berth uses the ${running} source.`)),
    h("p", null, "A change counts at once, unless its setting says otherwise. The engines and the keys have pages of their own. All other settings are in the host config."),
    form,
  ];
}

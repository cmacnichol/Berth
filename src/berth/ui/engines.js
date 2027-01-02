// The Engines page. The engines are among the settings that Berth keeps, so an edit here sends all
// settings, with one engine changed.

import { asOptions, edit, field, optionLines, problem, spelled, stalePanel } from "./entries.js";
import { ask, h, list, show, showFields } from "./dom.js";
import { count, SETTINGS } from "./words.js";

const FORMATS = { gguf: "GGUF", mlx: "MLX" };
const TASKS = {
  "chat,embeddings": "Chat and embeddings",
  chat: "Chat",
  embeddings: "Embeddings",
  images: "Images",
  video: "Video",
  speech: "Speech",
  transcription: "Transcription",
};
const CACHES = {
  persistent: "persistent: also after the model is unloaded",
  session: "session: while the model is loaded",
  off: "off",
};

// --- The list ---

const customOf = (settings, name) => settings.custom_options.engines[name] ?? [];

const fromHost = (names) =>
  names.length > 0 &&
  h("p", { class: "hint" }, `The custom options file on the host adds ${names.join(", ")}. Berth does not support custom options.`);

function noProgram(settings, engine) {
  if (!("program" in engine)) return null;
  const program = settings.programs.find((one) => one.name === engine.program && one.type === engine.type);
  if (!program) return `The host config has no program ${engine.program} for ${engine.type}, so this engine serves nothing.`;
  return program.found ? null : `The program ${engine.program} was not found on the host.`;
}

export function enginesPage(context) {
  const { settings } = context.store;
  const row = ([name, engine]) => {
    const wrong = noProgram(settings, engine);
    const facts = [
      ["Type", engine.type],
      ["Models", engine.formats.map((one) => FORMATS[one]).join(", ")],
      engine.program && ["Program", engine.program],
      engine.endpoint && ["Address", engine.endpoint],
      engine.ports && ["Ports", engine.ports],
      engine.memory_pool_gb && ["Memory pool", `${engine.memory_pool_gb} GB`],
      engine.memory_max_gb && ["Memory maximum", `${engine.memory_max_gb} GB`],
    ].filter(Boolean);
    return h(
      "li",
      { id: `engine-${name}` },
      h("h3", null, name),
      h("dl", { class: "facts" }, facts.map(([title, text]) => h("div", null, h("dt", null, title), h("dd", null, text)))),
      wrong && h("p", { class: "notice bad" }, wrong),
      fromHost(customOf(settings, name)),
      h(
        "p",
        { class: "actions" },
        h("a", { class: "button", id: `edit-${name}`, href: `#/engines/edit/${encodeURIComponent(name)}`, "aria-label": `Edit ${name}` }, "Edit"),
        h("button", { type: "button", id: `remove-${name}`, "aria-label": `Remove ${name}`, onclick: () => remove(context, name) }, "Remove"),
      ),
    );
  };
  const engines = Object.entries(settings.settings.engines);
  return [
    h("h1", { tabindex: "-1" }, "Engines"),
    settings.problems.length > 0 && h("div", { class: "notice bad" }, h("p", null, "These settings cannot be used:"), list(settings.problems)),
    h("p", null, "The inference servers on this host. A change counts for new loads. What is loaded stays until it is idle."),
    !settings.settings.memory && h("p", { class: "notice attention" }, "Set the memory budget and the model folders on the ", h("a", { href: "#/settings" }, "Settings page"), " first. An engine can be added after that."),
    h("p", { class: "actions" }, h("a", { class: "button main", href: "#/engines/new" }, "Add an engine")),
    engines.length ? h("ul", { class: "rows" }, engines.map(row)) : h("p", null, "There is none, so nothing can be served."),
  ];
}

async function remove(context, name) {
  const { version, settings } = context.store.settings;
  const omlx = settings.engines[name].type === "omlx";
  const agreed = await ask({
    title: `Remove ${name}?`,
    body: h(
      "p",
      null,
      omlx
        ? "Berth stops using this oMLX, which goes on running. None of its models may be loaded. Its key stays on the Keys page until you remove it there."
        : "Nothing new is loaded on it. Requests that are running finish, and its models are unloaded when they are idle.",
    ),
    yes: "Remove",
    danger: true,
  });
  if (!agreed) return;
  const { [name]: _, ...engines } = settings.engines;
  try {
    const saved = await edit("PUT", "settings", { version, body: { ...settings, engines }, yes: "Remove anyway" });
    if (saved) context.settingsSaved(saved, `Removed the engine ${name}.`);
  } catch (error) {
    if (error.code === "stale_version") {
      context.settingsSaved(error.data.settings, "Not removed: the settings were changed meanwhile. These are the current engines.");
    } else {
      const reasons = error.reasons ?? [];
      const isDefault = reasons.some((one) => one.startsWith("models.default_engine"));
      const hint = isDefault ? " Choose another default engine on the Settings page first." : "";
      context.failed(reasons.length ? new Error(`Not removed: ${reasons.join("; ")}.${hint}`) : error);
    }
  }
}

// --- The form ---

// What an engine of a type begins with. The rest is left to the user.
const START = {
  overhead_factor: 1.2,
  overhead_gb: 0,
  start_timeout_s: 300,
  context_length: { default: 16384 },
};

function fresh(type, { formats, profile_settings: settings }) {
  const engine = { ...START, type, formats: [...formats], settings: [...settings] };
  if (["llama-server", "crispasr"].includes(type)) engine.formats = ["gguf"];
  if (type === "omlx") engine.formats = ["mlx"];
  if (type === "basalt") engine.options = { "prompt-cache-mb": 2048 }; // it needs a limit
  if (type === "splash") engine.overhead_gb = 2;
  if (type === "crispasr") engine.overhead_gb = 1; // a long recording needs it beside the model
  return engine;
}

// The form holds text, as the user typed it. `asEngine` gives what is sent.
const asForm = (engine) => ({
  type: engine.type,
  program: engine.program ?? "",
  endpoint: engine.endpoint ?? "",
  formats: new Set(engine.formats),
  tasks: [...(engine.tasks ?? ["chat", "embeddings"])].sort().join(","),
  ports: engine.ports ?? "",
  options: optionLines(engine.options ?? {}),
  settings: new Set(engine.settings),
  context_default: String(engine.context_length?.default ?? ""),
  context_max: String(engine.context_length?.max ?? ""),
  overhead_factor: String(engine.overhead_factor),
  overhead_gb: String(engine.overhead_gb),
  start_timeout_s: String(engine.start_timeout_s),
  memory: engine.memory_pool_gb ? "pool" : "max",
  memory_gb: String(engine.memory_pool_gb ?? engine.memory_max_gb ?? ""),
  prompt_cache: engine.prompt_cache ?? "persistent",
  prompt_cache_gb: String(engine.prompt_cache_gb ?? ""),
  prompt_cache_daily_writes_gb: String(engine.prompt_cache_daily_writes_gb ?? ""),
});

const needsContext = (values) =>
  !["omlx", "basalt", "crispasr"].includes(values.type) && !["images", "video", "speech", "transcription"].includes(values.tasks);

function asEngine(values, { settings: has, formats, profile_settings: known }) {
  const number = (text) => (text.trim() === "" ? null : Number(text));
  const engine = {
    type: values.type,
    formats: formats.filter((one) => values.formats.has(one)),
    settings: known.filter((one) => values.settings.has(one) && (one !== "context_length" || needsContext(values))),
    overhead_factor: number(values.overhead_factor),
    overhead_gb: number(values.overhead_gb),
    start_timeout_s: number(values.start_timeout_s),
  };
  const add = (name, value) => {
    if (has.includes(name)) engine[name] = value;
  };
  add("program", values.program);
  add("endpoint", values.endpoint.trim());
  add("ports", values.ports.trim());
  add("tasks", values.tasks.split(","));
  const options = asOptions(values.options);
  add("options", Object.keys(options).length ? options : null);
  if (needsContext(values)) add("context_length", { default: number(values.context_default), max: number(values.context_max) });
  if (has.includes("memory_pool_gb")) engine[`memory_${values.memory}_gb`] = number(values.memory_gb);
  add("prompt_cache", values.prompt_cache);
  if (values.prompt_cache_gb.trim()) add("prompt_cache_gb", number(values.prompt_cache_gb));
  add("prompt_cache_daily_writes_gb", number(values.prompt_cache_daily_writes_gb));
  return engine;
}

export function enginePage(context, name) {
  const { store } = context;
  let opened = store.settings;
  const isNew = name === null;
  const was = isNew ? null : opened.settings.engines[name];
  if (!isNew && !was) {
    return [h("h1", { tabindex: "-1" }, "Engines"), h("p", { class: "notice bad" }, `There is no engine ${name}.`), h("p", null, h("a", { href: "#/engines" }, "All engines"))];
  }
  const types = store.host.engine_types;
  let values = asForm(was ?? fresh("llama-server", types["llama-server"]));
  let called = name ?? "";
  let overwrites = null; // the name of an engine that somebody else added meanwhile
  let busy = false;
  const trouble = h("div");
  const place = h("div", { class: "fields" });
  const redraw = () => showFields(place, fields());

  const input = (key, more) =>
    h("input", {
      id: `f-${key}`,
      type: "number",
      step: "any",
      min: 0,
      value: values[key],
      "aria-describedby": `f-${key}-hint`,
      oninput: (event) => (values[key] = event.target.value),
      ...more,
    });
  const text = (key, more) =>
    input(key, { type: "text", step: null, min: null, autocomplete: "off", autocapitalize: "off", spellcheck: "false", ...more });
  const choice = (key, options, changed) =>
    h(
      "select",
      {
        id: `f-${key}`,
        required: true, // counts only for one with an empty choice
        value: values[key],
        "aria-describedby": `f-${key}-hint`,
        onchange: (event) => {
          values[key] = event.target.value;
          changed?.();
        },
      },
      Object.entries(options).map(([value, label]) => h("option", { value }, label)),
    );
  const ticks = (key, title, options, hint) =>
    h(
      "fieldset",
      { class: "field ticks" },
      h("legend", null, title),
      options.map(([value, label]) =>
        h(
          "label",
          null,
          h("input", {
            type: "checkbox",
            id: `f-${key}-${value}`,
            checked: values[key].has(value),
            onchange: (event) => (event.target.checked ? values[key].add(value) : values[key].delete(value)),
          }),
          label,
        ),
      ),
      h("p", { class: "hint" }, hint),
    );

  const program = () => {
    const able = opened.programs.filter((one) => one.type === values.type);
    const names = [...new Set([...able.map((one) => one.name), values.program].filter(Boolean))];
    return field(
      "f-program",
      "Program",
      choice("program", { "": "Choose a program", ...Object.fromEntries(names.map((one) => [one, one])) }),
      able.length
        ? "The programs that the host config names for this type. Another one is added there, on the host."
        : `The host config names no program for ${values.type}. Add one there under programs, and restart Berth.`,
    );
  };

  function fields() {
    const type = types[values.type];
    const has = (key) => type.settings.includes(key);
    const offers = type.support_options;
    return [
      field(
        "f-name",
        "Name",
        h("input", {
          id: "f-name",
          type: "text",
          value: called,
          required: true,
          readonly: !isNew,
          maxlength: 64,
          pattern: "[A-Za-z0-9][A-Za-z0-9._\\-]*",
          autocomplete: "off",
          autocapitalize: "off",
          spellcheck: "false",
          "aria-describedby": "f-name-hint",
          oninput: (event) => (called = event.target.value),
        }),
        isNew ? "Workloads and model defaults refer to it. Letters, digits, and . _ - after the first one." : "It cannot be changed: workloads refer to it.",
      ),
      field(
        "f-type",
        "Type",
        choice("type", Object.fromEntries(Object.keys(types).map((one) => [one, one])), () => {
          values = asForm(fresh(values.type, types[values.type]));
          redraw();
        }),
        [isNew ? "" : "Another type starts from its own defaults, and none of this engine's models may be loaded.", type.support_notes].filter(Boolean).join(" "),
      ),
      has("program") && program(),
      has("endpoint") &&
        field("f-endpoint", "Address", text("endpoint", { required: true }), "Where it answers on this host: http, a loopback address such as 127.0.0.1, and its port. Berth sends its key there, which is on the Keys page. While a model is loaded, the address cannot be changed."),
      has("ports") && field("f-ports", "Ports", text("ports", { required: true, placeholder: "9100-9119" }), "A range on this host for the engine instances, one port for each loaded model. No other engine may use it."),
      type.formats.length > 1 &&
        ticks("formats", "Model formats", type.formats.map((one) => [one, FORMATS[one]]), "Which models it can be given."),
      has("tasks") && field("f-tasks", "Tasks", choice("tasks", TASKS, redraw), "Images, video, speech and transcription each need an engine of their own."),
      needsContext(values) && [
        field("f-context_default", "Default context length", input("context_default", { min: 1, step: 1, required: true }), "Tokens for one request, when the workload and the model default say nothing and it is not known what is supported. llama-server always uses it for embeddings and rerank, and Splash only when it has a longest length below the model's."),
        field("f-context_max", "Longest context length", input("context_max", { min: 1, step: 1 }), "The most that Berth chooses by itself. A length that somebody sets may be above it. Left empty, there is no limit."),
      ],
      has("memory_pool_gb") && [
        field("f-memory", "Memory", choice("memory", { pool: "Memory pool: a part of the budget for it alone", max: "Memory maximum: shares the budget with the other engines" }), "A pool is kept for it whether or not it is full."),
        field("f-memory_gb", "Size of that", input("memory_gb", { required: true }), "GB."),
      ],
      field("f-overhead_factor", "Memory for each GB of files", input("overhead_factor", { min: 1, required: true }), "Berth estimates the memory of a load as the size of its files times this."),
      field("f-overhead_gb", "Memory for each load", input("overhead_gb", { required: true }), "GB that are added once to that estimate."),
      field("f-start_timeout_s", "Longest start", input("start_timeout_s", { required: true }), "Seconds until a load that is not ready has failed."),
      has("prompt_cache") && [
        field("f-prompt_cache", "Prompt cache on disk", choice("prompt_cache", CACHES), "persistent keeps prompts and replies unencrypted on this computer's disk. A profile can only lower it."),
        field("f-prompt_cache_gb", "Size of the prompt cache", input("prompt_cache_gb"), "GB on the disk for each engine instance. Left empty, 32 GiB."),
        field("f-prompt_cache_daily_writes_gb", "Writes in a day", input("prompt_cache_daily_writes_gb"), "GB that each engine instance may write to that cache in a day. Left empty, there is no limit."),
      ],
      has("options") && [
        field(
          "f-options",
          "Engine options",
          h("textarea", { id: "f-options", rows: 4, spellcheck: "false", autocapitalize: "off", autocomplete: "off", value: values.options, "aria-describedby": "f-options-hint", oninput: (event) => (values.options = event.target.value) }),
          "For every load of this engine, one on each line, as name = value. A name alone turns one on. A workload or model can replace each.",
        ),
        offers.length > 0 &&
          h("details", { class: "hint" }, h("summary", null, `The ${count(offers.length, "option")} that ${values.type} takes`), h("ul", null, offers.map((one) => h("li", null, spelled(one))))),
      ],
      ticks(
        "settings",
        "What workloads and models may set",
        type.profile_settings.filter((one) => one !== "context_length" || needsContext(values)).map((one) => [one, SETTINGS[one].label]),
        "A workload or model that sets another one is not served.",
      ),
      fromHost(isNew ? [] : customOf(opened, name)),
    ].flat(Infinity);
  }

  const send = async (event) => {
    event?.preventDefault();
    if (busy) return;
    busy = true;
    show(trouble);
    const target = called.trim();
    const tell = (panel) => {
      show(trouble, panel);
      panel.focus();
    };
    try {
      if (isNew && Object.hasOwn(opened.settings.engines, target) && target !== overwrites) {
        throw new Error(`There is already an engine named ${target}.`);
      }
      const engine = asEngine(values, types[values.type]);
      const engines = { ...opened.settings.engines, [target]: engine };
      const saved = await edit("PUT", "settings", { version: opened.version, body: { ...opened.settings, engines }, yes: "Save anyway" });
      if (saved) {
        const slow = isNew ? "" : ` It counts for new loads. A model that is loaded stays as it is until it is idle for its unload time.`;
        const key = isNew && values.type === "omlx" ? " If it asks for a key, set that on the Keys page." : "";
        context.settingsSaved(saved, `Saved the engine ${target}.${slow}${key}`, "#/engines");
      }
    } catch (error) {
      if (error.code !== "stale_version") {
        tell(problem(error));
        return;
      }
      const now = error.data.settings;
      tell(
        stalePanel({
          was: opened.settings.engines[target],
          now: now.settings.engines[target],
          what: "engine",
          keep: () => {
            opened = now;
            overwrites = target;
            form.requestSubmit(); // the fields are checked as for any save
          },
          discard: () => context.settingsSaved(now, "These are the current engines.", "#/engines"),
        }),
      );
    } finally {
      busy = false;
    }
  };
  const form = h(
    "form",
    { onsubmit: send, autocomplete: "off" },
    place,
    trouble,
    h("p", { class: "actions" }, h("button", { type: "submit", class: "main" }, "Save"), h("a", { class: "button", href: "#/engines" }, "Cancel")),
  );
  redraw();
  return [
    h("h1", { tabindex: "-1" }, isNew ? "Add an engine" : `Engine ${name}`),
    !isNew && h("p", null, "A change counts for new loads. What is loaded stays until it is idle."),
    form,
  ];
}

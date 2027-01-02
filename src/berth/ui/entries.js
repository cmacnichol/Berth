// Workloads, registered models, model defaults, export and import.

import { call, entryPath, Refused } from "./api.js";
import { ask, h, list, show, showFields } from "./dom.js";
import { chooseFile } from "./files.js";
import { PHASES } from "./state.js";
import { count, engineOf, KEEP_LOADED, SECTIONS, served, SETTINGS, size, tokens } from "./words.js";

// --- Sending an edit ---

// Asks first when Berth says that the edit does more than change its own entry. Resolves to the
// entries as they are afterwards, or null when the user did not agree.
export async function edit(method, path, { version, body, yes }) {
  try {
    return await call(method, path, { query: { version }, body });
  } catch (error) {
    if (error.code !== "confirm_needed") throw error;
    const { unavailable, switches_with: switches, replaces } = error.data;
    const agreed = await ask({
      title: "This affects more than you changed",
      body: [
        Object.keys(unavailable).length > 0 && [
          h("p", null, "These can be served now and would become unavailable:"),
          h(
            "dl",
            { class: "effects" },
            Object.entries(unavailable).map(([name, reasons]) => [
              h("dt", null, name),
              reasons.map((reason) => h("dd", null, reason)),
            ]),
          ),
        ],
        switches.length > 0 &&
          h(
            "p",
            null,
            `${switches.join(", ")} ${switches.length === 1 ? "uses" : "use"} the same model ` +
              "with other load settings. Its engine holds a model only once, so requests that " +
              "alternate would load it again each time.",
          ),
        Object.keys(replaces).length > 0 && [
          h("p", null, "The import would change or remove what Berth has now:"),
          h(
            "dl",
            { class: "effects" },
            Object.entries(replaces).map(([section, names]) => [
              h("dt", null, SECTIONS[section]),
              h("dd", null, names.join(", ")),
            ]),
          ),
        ],
      ].flat(),
      yes,
      danger: true,
    });
    return agreed ? call(method, path, { query: { version, confirm: "true" }, body }) : null;
  }
}

export function problem(error) {
  const reasons = error instanceof Refused ? error.reasons : [];
  return h(
    "div",
    { class: "notice bad", role: "alert", tabindex: "-1" },
    reasons.length
      ? [h("p", null, "Not saved. Berth cannot use this:"), list(reasons)]
      : h("p", null, error.message),
  );
}

async function remove(context, section, kind, name, question) {
  const agreed = await ask({
    title: `Delete ${name}?`,
    body: h("p", null, question),
    yes: "Delete",
    danger: true,
  });
  if (!agreed) return;
  try {
    const { version } = context.store.entries;
    const after = await edit("DELETE", entryPath(section, name), { version, yes: "Delete anyway" });
    if (after) context.saved(after, `Deleted ${kind} ${name}.`);
  } catch (error) {
    if (error.code === "stale_version") {
      const message = "Not deleted: something was edited meanwhile. This is the current list.";
      context.saved(error.data.entries, message, "bad");
    } else {
      context.failed(error);
    }
  }
}

// --- What two versions of an entry differ in ---

function flat(value, path = "") {
  if (value === null || typeof value !== "object") return { [path]: String(value) };
  return Object.assign(
    {},
    ...Object.entries(value).map(([key, inner]) => flat(inner, path ? `${path}.${key}` : key)),
  );
}

const SHOWN_ONLY = ["reasons", "served", "switches_with"];

function asWritten(entry) {
  if (!entry) return {};
  return flat(Object.fromEntries(Object.entries(entry).filter(([key]) => !SHOWN_ONLY.includes(key))));
}

export function stalePanel({ was, now, what, keep, discard }) {
  const [before, after] = [asWritten(was), asWritten(now)];
  const changed = [...new Set([...Object.keys(before), ...Object.keys(after)])].filter(
    (key) => before[key] !== after[key],
  );
  let said;
  if (!now && was) said = h("p", null, `This ${what} was deleted meanwhile.`);
  else if (!changed.length) said = h("p", null, `Another entry has changed. This ${what} has not.`);
  else {
    said = h(
      "table",
      null,
      h("caption", null, `${was ? `This ${what} has changed` : `Someone else created this ${what}`}`),
      h(
        "thead",
        null,
        h("tr", null, ["Setting", "When you opened it", "Now"].map((text) => h("th", { scope: "col" }, text))),
      ),
      h(
        "tbody",
        null,
        changed.map((key) =>
          h(
            "tr",
            null,
            h("th", { scope: "row" }, key),
            h("td", null, before[key] ?? "Left out"),
            h("td", null, after[key] ?? "Left out"),
          ),
        ),
      ),
    );
  }
  return h(
    "div",
    { class: "notice attention", role: "alert", tabindex: "-1" },
    h("p", null, "Not saved: something was edited since you opened this page."),
    said,
    h(
      "p",
      { class: "actions" },
      h("button", { type: "button", class: "main", onclick: keep }, "Save mine over it"),
      h("button", { type: "button", onclick: discard }, "Discard mine"),
    ),
  );
}

// --- Forms ---

export const field = (id, label, control, hint) =>
  h(
    "div",
    { class: "field" },
    h("label", { for: id }, label),
    control,
    hint && h("p", { class: "hint", id: `${id}-hint` }, hint),
  );

// An option of a support profile, with what may be written for it.
export function spelled(option) {
  if (option.kind === "flag") return option.name;
  if (option.kind === "true or false") return `${option.name} = ${option.kind}`;
  return `${option.name} = ${option.choices.length ? option.choices.join(" or ") : `a ${option.kind}`}`;
}

// Engine options as text, one on each line. Text that would be read as something else is quoted.
export function optionLines(options) {
  const written = (value) => {
    if (typeof value !== "string") return String(value);
    const same = optionValue(value) === value && value.trim() === value && !/[\r\n]/.test(value);
    return same && value !== "" ? value : JSON.stringify(value);
  };
  return Object.entries(options)
    .map(([name, value]) => (value === true ? name : `${name} = ${written(value)}`))
    .join("\n");
}

function optionValue(text) {
  if (text === "true" || text === "false") return text === "true";
  if (text.startsWith('"')) {
    try {
      const inner = JSON.parse(text);
      if (typeof inner === "string") return inner;
    } catch {
      // Not quoted text, so it is taken as it is.
    }
  }
  // A number that loses nothing but zeros at the end of its decimals: 1.0 is 1, 007 and a long one stay text.
  const short = text.includes(".") ? text.replace(/\.?0+$/, "") : text;
  return text !== "" && String(Number(text)) === short && Number.isFinite(Number(text)) ? Number(text) : text;
}

// Also takes what a command line has: `--cache-ram 4096`.
export function asOptions(text) {
  const options = new Map();
  for (const line of text.split("\n").map((one) => one.trim()).filter(Boolean)) {
    const [, given, separator, value] = /^(?:--)?([^\s=]+)(\s*=\s*|\s+)?(.*)$/.exec(line) ?? [];
    if (!given) throw new Error(`Engine options: ${line} has no name.`);
    const name = given.replaceAll("_", "-"); // as oMLX writes them
    if (options.has(name)) throw new Error(`Engine options: ${name} is there twice.`);
    options.set(name, separator === undefined ? true : optionValue(value));
  }
  return Object.fromEntries(options);
}

const asText = (profile = {}) =>
  Object.fromEntries(
    Object.entries(profile).map(([name, value]) => [name, name === "options" ? optionLines(value) : String(value)]),
  );

function asProfile(values) {
  const profile = {};
  for (const [name, text] of Object.entries(values)) {
    if (text === "") continue;
    if (name === "drafting") profile[name] = text === "true";
    else if (["task", "draft", "prompt_cache", "keep_loaded"].includes(name)) profile[name] = text;
    else if (name === "options") profile[name] = asOptions(text);
    else profile[name] = text.trim() === "" || Number.isNaN(Number(text)) ? text : Number(text);
  }
  return profile;
}

const plain = (setting, value) => {
  if (setting === "options") return optionLines(value).replaceAll("\n", ", ");
  if (setting === "keep_loaded") return KEEP_LOADED[value];
  if (typeof value !== "boolean") return String(value);
  return value ? "on" : "off";
};

// What Berth says about the context length of a form that is not saved yet: what is supported, what
// bounds it, and what is doubtful about a longer one. `asked` gives the question, or null.
function contextAdvice(asked) {
  const element = h("p", { class: "hint", id: "f-context_length-supported", role: "status" });
  let timer;
  let latest = 0;
  // A text that stays the same is not put there again, or a screen reader would repeat it.
  const say = (text, warnings = []) => {
    const parts = [text, ...warnings.map((one) => h("span", { class: "attention" }, ` ${one}.`))];
    if (element.textContent !== parts.map((one) => one.textContent ?? one).join("")) show(element, parts);
  };
  const tell = ({ context_length: length, context, reasons = [], unread }) => {
    const input = element.parentElement?.querySelector("input");
    // What the model default says stays as it is.
    if (input?.placeholder.startsWith("Default")) {
      input.placeholder = context && length !== null && context.set_by !== "profile" ? `Default: ${length}` : "Default";
    }
    if (unread) return say("Supported: not known, because a setting is not complete or Berth does not answer.");
    if (!context) return say(reasons.length ? `Supported: not known. This cannot be served: ${reasons.join("; ")}.` : "");
    const { supported, bound, model, set_by: from, warnings, picked_at_load: picked, sized_at_load: sized } = context;
    if (picked) {
      const most = model === null ? "" : `, at most the ${tokens(model)} that the model was made for`;
      return say(
        `Left empty, the engine picks the length when it loads the model: what fits in the memory reserved for the load${most}. The State page shows it then. More memory gives a longer one.`,
        warnings,
      );
    }
    const why = {
      model: "the length that the model was made for",
      memory: "what the memory has room for, by an estimate",
      engine: "the engine's maximum",
    }[bound];
    const known =
      supported === null
        ? `Supported: not known.${model === null ? "" : ` The model was made for ${tokens(model)}.`}`
        : `Supported: ${tokens(supported)}, ${why}.`;
    const own =
      supported !== null && from === "engine"
        ? ` Left empty, this engine gives its default of ${tokens(length)}, because it takes the memory for all of it at once.`
        : "";
    const each = sized
      ? " This is the most. Each time the model is loaded, it gets what fits in the memory that is free then, and it is loaded again when a request needs more."
      : "";
    say(known + own + each, warnings);
  };
  const look = async (mine) => {
    let answer;
    try {
      const question = asked();
      answer = question ? await call("POST", "context-length", { body: question }) : {};
    } catch {
      answer = { unread: true };
    }
    if (mine === latest && element.isConnected) tell(answer);
  };
  return {
    element,
    look: () => {
      const mine = ++latest; // at once, so that an answer on the way is late from now on
      clearTimeout(timer);
      timer = setTimeout(() => look(mine), 300);
    },
  };
}

const doubts = (one) => (one.served?.context?.warnings ?? []).map((text) => h("p", { class: "attention" }, `${text}.`));

// The engine and settings part, which a workload and a model default share. `values` and `chosen`
// hold what the user has entered, as text; empty means left out.
function settingsFields({ host, model, fallback, values, chosen, redraw, advice }) {
  const format = model?.format;
  const engines = host.engines.filter((engine) => !format || engine.formats.includes(format));
  // Berth says which engine it picks when none is named here: it depends on the task.
  const task = values.task || fallback?.profile?.task || host.setting_defaults.task;
  const picked = model?.engine_by_default[task];
  const inheritedEngine = fallback?.engine ?? picked?.engine;
  const inheritedFrom = fallback?.engine
    ? "As the model default"
    : picked?.engine_from === "catalog"
      ? "Suggested in the catalog"
      : "Default";
  const name = chosen.engine || inheritedEngine;
  const engine = host.engines.find((one) => one.name === name);
  // Without a named engine, a task counts when the engine Berth picks for it can be given it.
  const automatic = !chosen.engine && !fallback?.engine;
  const canBeGiven = (one) => {
    const pick = host.engines.find((each) => each.name === model?.engine_by_default[one]?.engine);
    return pick?.tasks.includes(one) && pick.settings.includes("task");
  };
  const tasks = automatic
    ? Object.keys(model?.engine_by_default ?? {}).filter(canBeGiven)
    : (engine?.tasks ?? []);
  const allowed = (setting) =>
    engine?.settings.includes(setting === "draft" ? "drafting" : setting) ?? false;
  // Only Splash has this setting. Elsewhere `off` can be saved, and undoes the model default's.
  const noCache = engine !== undefined && !engine.prompt_cache;
  const cache = () => values.prompt_cache || fallback?.profile?.prompt_cache;
  const cacheInTheWay = noCache && Boolean(cache()) && cache() !== "off";
  // The task is what finds an engine, so it can be chosen when there is none for this one.
  const offered = (setting) =>
    allowed(setting) || (setting === "task" && automatic && tasks.length > 0);

  function inherited(setting) {
    const given = fallback?.profile?.[setting];
    if (given !== undefined) return `As the model default: ${plain(setting, given)}`;
    if (!offered(setting)) return "Left out";
    const value =
      setting === "context_length"
        ? engine?.context_length?.default
        : setting === "prompt_cache"
          ? engine?.prompt_cache
          : setting === "drafting"
            ? (engine?.drafting ?? host.setting_defaults.drafting)
            : host.setting_defaults[setting];
    if (value !== undefined && value !== null) return `Default: ${plain(setting, value)}`;
    return { gpu_layers: "The engine decides", memory_gb: "Estimated", draft: "The only one" }[
      setting
    ];
  }

  function control(setting) {
    const id = `f-${setting}`;
    const shared = {
      id,
      value: values[setting] ?? "",
      "aria-describedby": setting === "context_length" ? `${id}-hint ${advice.element.id}` : `${id}-hint`,
      oninput: (event) => {
        values[setting] = event.target.value;
        advice.look();
        // Another task can mean another engine, and what is said about the cache depends on it.
        if (setting === "task" || setting === "prompt_cache") redraw();
      },
    };
    const options = {
      task: [...new Set([...tasks, values.task].filter(Boolean))].map((one) => [
        one,
        one,
      ]),
      drafting: [["true", "on"], ["false", "off"]],
      keep_loaded: Object.entries(KEEP_LOADED),
      prompt_cache: ["persistent", "session", "off"]
        .filter((one) => !noCache || one === "off" || one === values.prompt_cache)
        .map((one) => [one, one]),
      draft: [
        ...new Set([...Object.keys(model?.drafts ?? {}), values.draft].filter(Boolean)),
      ].map((one) => [one, one]),
    }[setting];
    if (options) {
      return h(
        "select",
        shared,
        h("option", { value: "" }, inherited(setting) ?? ""),
        options.map(([value, text]) => h("option", { value }, text)),
      );
    }
    if (setting === "gpu_layers") {
      return h("input", { ...shared, type: "text", placeholder: inherited(setting), autocomplete: "off" });
    }
    if (setting === "options") {
      const offers = engine?.support_options;
      return [
        h("textarea", { ...shared, rows: 4, spellcheck: "false", autocapitalize: "off", autocomplete: "off" }),
        // Some engine types have dozens, so they are not part of the hint.
        offers?.length
          ? h(
              "details",
              { class: "hint" },
              h("summary", null, `The ${offers.length} options that ${name} takes`),
              h("ul", null, offers.map((one) => h("li", null, spelled(one)))),
            )
          : null,
      ];
    }
    const limits = {
      context_length: { min: 1, step: 1 },
      parallel: { min: 1, max: host.max_parallel, step: 1 },
      idle_unload_s: { min: 1, step: 1 },
      memory_gb: { min: 0, step: "any" },
    }[setting];
    return h("input", { ...shared, ...limits, type: "number", placeholder: inherited(setting) });
  }

  const hint = (setting) => {
    if (setting === "task" && offered(setting) && !engine?.tasks.includes(task)) {
      const why = engine ? `${name} cannot serve ${task}.` : `There is no engine for ${task} by default.`;
      return `${why} Choose ${tasks.join(" or ")} to save.`;
    }
    if (setting === "prompt_cache" && noCache) {
      return cacheInTheWay
        ? `${name} does not have this setting. Choose off to save.`
        : `${name} does not have this setting, so off changes nothing.`;
    }
    if (!allowed(setting) && values[setting]) {
      return `${name ?? "This engine"} does not allow this. Leave it out to save.`;
    }
    if (setting === "drafting" && !Object.keys(model?.drafts ?? {}).length) {
      return "This model has no draft.";
    }
    const also = setting === "options" && fallback?.profile?.options;
    const none = setting === "options" && engine?.support_options?.length === 0;
    return (
      SETTINGS[setting].hint +
      (none ? ` ${name} takes none yet.` : "") +
      (also ? ` Added to those of the model default: ${plain(setting, also)}.` : "")
    );
  };

  advice.look();
  return [
    field(
      "f-engine",
      "Engine",
      h(
        "select",
        {
          id: "f-engine",
          value: chosen.engine,
          "aria-describedby": "f-engine-hint",
          onchange: (event) => {
            chosen.engine = event.target.value;
            redraw();
          },
        },
        h(
          "option",
          { value: "" },
          inheritedEngine ? `${inheritedFrom}: ${inheritedEngine}` : "No default",
        ),
        [...new Set([...engines.map((one) => one.name), chosen.engine].filter(Boolean))].map((one) =>
          h("option", { value: one }, one),
        ),
      ),
      (format ? `Only engines that serve ${format} are listed.` : "Choose a model first.") +
        (engine?.support_notes ? ` ${engine.support_notes}` : "") +
        (engine?.prompt_cache === "persistent"
          ? " It keeps prompts and replies unencrypted on disk. To turn that off, set the engine's prompt cache to off on the Engines page."
          : ""),
    ),
    Object.keys(SETTINGS)
      .filter(
        (setting) =>
          offered(setting) || values[setting] || (setting === "prompt_cache" && cacheInTheWay),
      )
      .filter((setting) => setting !== "draft" || Object.keys(model?.drafts ?? {}).length || values.draft)
      .map((setting) => {
        const shown = field(`f-${setting}`, SETTINGS[setting].label, control(setting), hint(setting));
        if (setting === "context_length") shown.append(advice.element);
        return shown;
      }),
  ];
}

// One form that edits one entry. `draw` gives its fields, `body` what to send.
function form({ context, section, key, what, name, fields, body, yes, submit, after, reopen }) {
  let base = context.store.entries;
  let overwrites = null; // the name of someone else's entry that the user chose to save over
  const place = h("div", { class: "fields" });
  const trouble = h("div");
  let busy = false;

  const redraw = () => showFields(place, fields(redraw));
  const tell = (panel) => {
    show(trouble, panel);
    panel.focus();
  };

  async function save(event) {
    event.preventDefault();
    if (busy) return;
    busy = true;
    show(trouble);
    const target = name();
    try {
      if (what.isNew && base[key][target] && target !== overwrites) {
        tell(problem(new Error(`There is already a ${what.kind} named ${target}.`)));
        return;
      }
      const request = { version: base.version, body: body(), yes };
      const result = await edit("PUT", entryPath(section, target), request);
      if (result) after(result, target);
      else send.focus();
    } catch (error) {
      if (error.code !== "stale_version") {
        tell(problem(error));
        return;
      }
      const now = error.data.entries;
      const was = base;
      tell(
        stalePanel({
          was: was[key][target],
          now: now[key][target],
          what: what.kind,
          keep: () => {
            base = now;
            overwrites = target;
            element.requestSubmit(); // the fields are checked as for any save
          },
          discard: () => {
            context.store.entries = now;
            reopen();
          },
        }),
      );
    } finally {
      busy = false;
    }
  }

  redraw();
  const send = h("button", { type: "submit", class: "main" }, submit);
  const element = h(
    "form",
    { onsubmit: save, autocomplete: "off" },
    place,
    trouble,
    h(
      "p",
      { class: "actions" },
      send,
      h("a", { class: "button", href: `#/${what.list}` }, "Cancel"),
    ),
  );
  return element;
}

const NAME_HINT = "Letters, digits, and . _ : / @ - after the first one.";
const nameInput = (id, value, isNew, oninput) =>
  h("input", {
    id,
    type: "text",
    value,
    required: true,
    readonly: !isNew,
    maxlength: 128,
    pattern: "[A-Za-z0-9][A-Za-z0-9._:\\/@\\-]*",
    title: NAME_HINT,
    spellcheck: "false",
    autocapitalize: "off",
    "aria-describedby": `${id}-hint`,
    oninput,
  });

// --- Searching a list ---

// What the user looks for on a page. `fits` is given the names of an entry and what it is served as.
function searchOf(context, page) {
  const { text = "", task = "", engine = "" } = context.store.searches[page] ?? {};
  const part = text.trim().toLowerCase();
  return {
    text,
    task,
    engine,
    isSet: Boolean(part || task || engine),
    fits: (names, served) =>
      names.some((name) => name.toLowerCase().includes(part)) &&
      (!task || served?.task === task) && // a name that cannot be served has neither
      (!engine || served?.engine === engine),
  };
}

// The page keeps these fields while it draws itself again, so what is in them is only set here at
// first. "Clear search" resets them.
function searchForm(context, page, label, search, all) {
  const change = (event) => context.search(page, { [event.target.name]: event.target.value });
  const filter = (name, title, every) => {
    // One that is chosen stays in the list, also when it occurs no more.
    const values = new Set([...all.map(([, one]) => one.served?.[name]), search[name]].filter(Boolean));
    return field(
      `find-${name}`,
      title,
      h(
        "select",
        { id: `find-${name}`, name, value: search[name], onchange: change },
        h("option", { value: "" }, every),
        [...values].sort().map((value) => h("option", { value }, value)),
      ),
    );
  };
  return h(
    "form",
    {
      id: "find",
      class: "search",
      role: "search",
      autocomplete: "off",
      "data-keep": true,
      onsubmit: (event) => event.preventDefault(),
      onreset: () => context.search(page, { text: "", task: "", engine: "" }),
    },
    field(
      "find-text",
      label,
      h("input", {
        id: "find-text",
        name: "text",
        type: "search",
        value: search.text,
        spellcheck: "false",
        autocapitalize: "off",
        oninput: change,
      }),
    ),
    filter("task", "Task", "All tasks"),
    filter("engine", "Engine", "All engines"),
  );
}

// How many are shown, for each kind of entry on the page: those found, all, and its name. "Clear
// search" is here and not in the form, whose fields would change their width with the first letter.
function howMany(search, ...kinds) {
  const counts = kinds
    .filter(([, all]) => all.length > 0)
    .map(([found, all, ...name]) => (search.isSet ? `${found.length} of ` : "") + count(all.length, ...name))
    .join(", ");
  const any = kinds.some(([found]) => found.length > 0);
  return h(
    "div",
    { id: "found", class: "found", "data-keep": true },
    h(
      "p",
      { id: "how-many", class: "hint", role: "status", "data-keep": true },
      any ? counts : `Nothing fits this search: ${counts}.`,
    ),
    search.isSet &&
      h("button", { type: "reset", form: "find", id: "find-clear", "data-next": "find-text" }, "Clear search"),
  );
}

// --- Workloads ---

export function workloadsPage(context) {
  const { workloads } = context.store.entries;
  const all = Object.entries(workloads);
  const search = searchOf(context, "workloads");
  const found = all.filter(([name, one]) => search.fits([name, one.alias], one.served));
  return [
    heading("Workloads", "#/workloads/new", "New workload"),
    h("p", { class: "lead" }, "The names clients ask for, each with the model behind it."),
    all.length > 0 && [
      searchForm(context, "workloads", "Search by name or model", search, all),
      howMany(search, [found, all, "workload"]),
    ],
    all.length
      ? h(
          "ul",
          { class: "rows" },
          found.map(([name, one]) =>
            h(
              "li",
              null,
              h(
                "div",
                { class: "named" },
                h("h3", null, h("a", { id: `w-${name}`, href: editing("workloads", name) }, name)),
                copyButton(context, name, `w-${name}`),
              ),
              h("p", null, one.alias, one.served && ` on ${engineOf(one.served)}`),
              one.served && h("p", { class: "hint" }, served(one.served)),
              doubts(one),
              reasonsOf(one),
              one.switches_with.length > 0 &&
                h(
                  "p",
                  { class: "attention" },
                  `Switches its model back and forth with ${one.switches_with.join(", ")}.`,
                ),
              h(
                "p",
                { class: "actions" },
                loadButton(context, name, one, `w-${name}`),
                measureButton(context, name, one, `w-${name}`),
                h("a", { id: `edit-${name}`, class: "button", href: editing("workloads", name), "aria-label": `Edit ${name}` }, "Edit"),
                deleteButton(name, () =>
                  remove(
                    context,
                    "workloads",
                    "workload",
                    name,
                    "Clients that ask for it get an error from then on. The model itself stays.",
                  ),
                ),
              ),
            ),
          ),
        )
      : h("p", { class: "empty" }, "There are no workloads. Clients can still ask for a model by its alias."),
  ];
}

export function workloadPage(context, name, alias) {
  const { entries, host } = context.store;
  const one = name === null ? null : entries.workloads[name];
  if (name !== null && !one) return gone("workload", name, "workloads");
  const chosen = { name: name ?? "", alias: one?.alias ?? alias ?? "", engine: one?.engine ?? "" };
  const values = asText(one?.profile);
  const known = Object.keys(entries.models);
  const body = () => ({ alias: chosen.alias, engine: chosen.engine || null, profile: asProfile(values) });
  // The name has no part in it, and may not be typed yet.
  const advice = contextAdvice(() => (chosen.alias ? { ...body(), workload: name ?? "new" } : null));

  const fields = (redraw) => [
    field(
      "f-name",
      "Name",
      nameInput("f-name", chosen.name, name === null, (event) => (chosen.name = event.target.value)),
      name === null ? NAME_HINT : "To rename it, create another one and delete this.",
    ),
    field(
      "f-alias",
      "Model",
      h(
        "select",
        {
          id: "f-alias",
          required: true,
          value: chosen.alias,
          "aria-describedby": "f-alias-hint",
          onchange: (event) => {
            chosen.alias = event.target.value;
            redraw();
          },
        },
        h("option", { value: "" }, "Choose a model"),
        chosen.alias && !known.includes(chosen.alias)
          ? h("option", { value: chosen.alias }, `${chosen.alias} (${missing(host)})`)
          : null,
        known.map((each) => h("option", { value: each }, each)),
      ),
      "Requests that are waiting or running finish on the model they were given.",
    ),
    h("h2", null, "Engine profile"),
    h("p", { class: "hint" }, "What you leave empty comes from the model default, then from the host."),
    settingsFields({
      host,
      model: entries.models[chosen.alias],
      fallback: entries.model_defaults[chosen.alias],
      values,
      chosen,
      redraw,
      advice,
    }),
  ];
  return [
    h("h1", { tabindex: "-1" }, name === null ? "New workload" : name),
    one && now(one),
    form({
      context,
      section: "workloads",
      key: "workloads",
      what: { kind: "workload", list: "workloads", isNew: name === null },
      name: () => chosen.name,
      fields,
      body,
      yes: "Save anyway",
      submit: "Save workload",
      after: (result, saved) => context.saved(result, `Saved workload ${saved}.`, "good", "#/workloads"),
      reopen: context.reopen,
    }),
  ];
}

// --- Models ---

const fromCatalog = (host) => host.model_source === "catalog";
const missing = (host) => (fromCatalog(host) ? "not in the catalog" : "not registered");

const filesOf = (one) =>
  one.files
    ? h("p", { class: "path" }, one.files.model)
    : h(
        "p",
        null,
        `${one.size_bytes ? size(one.size_bytes) : "Size not known"}, `,
        one.on_serving_tier
          ? "on the serving tier"
          : "not on the serving tier, so the next request waits for a copy",
      );

export function modelsPage(context) {
  const { models, model_defaults: defaults, workloads } = context.store.entries;
  const catalog = fromCatalog(context.store.host);
  const all = Object.entries(models);
  const allStray = Object.entries(defaults).filter(([alias]) => !models[alias]);
  const search = searchOf(context, "models");
  const found = all.filter(([alias, one]) => search.fits([alias], one.served));
  const stray = allStray.filter(([alias]) => search.fits([alias], null));
  return [
    catalog ? h("h1", { tabindex: "-1" }, "Models") : heading("Models", "#/models/new", "Register a model"),
    h(
      "p",
      { class: "lead" },
      catalog
        ? "The catalog's models. Their aliases and files are managed there."
        : "Model files you have put in the model folders. Berth only reads their names and sizes.",
    ),
    all.length + allStray.length > 0 && [
      searchForm(context, "models", "Search by name", search, all),
      howMany(search, [found, all, "model"], [stray, allStray, "default without a model", "defaults without a model"]),
    ],
    all.length
      ? h(
          "ul",
          { class: "rows" },
          found.map(([alias, one]) => {
            const users = Object.keys(workloads).filter((name) => workloads[name].alias === alias);
            return h(
              "li",
              null,
              h(
                "div",
                { class: "named" },
                h(
                  "h3",
                  null,
                  h("a", { id: `m-${alias}`, href: editing("models", alias) }, alias),
                  " ",
                  h("span", { class: "kind" }, one.format),
                ),
                copyButton(context, alias, `m-${alias}`),
              ),
              filesOf(one),
              one.served && h("p", { class: "hint" }, `${engineOf(one.served)}, ${served(one.served)}`),
              doubts(one),
              reasonsOf(one),
              h("p", { class: "hint" }, users.length ? `Used by ${users.join(", ")}` : "No workload uses it"),
              h(
                "p",
                { class: "actions" },
                loadButton(context, alias, one, `m-${alias}`),
                measureButton(context, alias, one, `m-${alias}`),
                !catalog && deleteButton(alias, () =>
                  remove(
                    context,
                    "models",
                    "model",
                    alias,
                    "Berth forgets the model. Its files stay on disk, and workloads that use it are kept.",
                  ),
                ),
              ),
            );
          }),
        )
      : h(
          "p",
          { class: "empty" },
          catalog
            ? "The catalog lists no models."
            : "No model is registered. Put its files in a model folder first.",
        ),
    stray.length > 0 && [
      h("h2", null, "Defaults without a model"),
      h(
        "ul",
        { class: "rows" },
        stray.map(([alias, one]) =>
          h(
            "li",
            null,
            h("h3", null, alias),
            reasonsOf(one),
            h(
              "p",
              { class: "actions" },
              deleteButton(`the default of ${alias}`, () =>
                remove(context, "model-defaults", "the default of", alias, "A model with this alias would use it again."),
              ),
            ),
          ),
        ),
      ),
    ],
  ];
}

// On the page of one model, at its top.
const modelHeading = (alias) =>
  h(
    "div",
    { class: "heading" },
    h("h1", { tabindex: "-1" }, alias),
    h(
      "a",
      { class: "button", href: `#/workloads/new/${encodeURIComponent(alias)}`, "aria-label": `New workload for ${alias}` },
      "New workload",
    ),
  );

export function modelPage(context, alias) {
  const { entries } = context.store;
  const one = alias === null ? null : entries.models[alias];
  const catalog = fromCatalog(context.store.host);
  if ((alias !== null || catalog) && !one) return gone("model", alias ?? "that", "models");
  if (catalog) return catalogModelPage(context, alias, one);
  const chosen = {
    alias: alias ?? "",
    format: one?.format ?? "gguf",
    model: one?.files.model ?? "",
    projector: one?.files.projector ?? "",
    codec: one?.files.codec ?? "",
    drafts: Object.entries(one?.drafts ?? {}).map(([name, path]) => ({ name, path })),
  };

  function pathField(id, label, target, key, redraw, { required, hint, folders = false, either = false }) {
    const pick = async () => {
      const path = await chooseFile({ folders, either });
      if (path !== null) {
        target[key] = path;
        redraw();
      }
    };
    return field(
      id,
      label,
      h(
        "div",
        { class: "with-button" },
        h("input", {
          id,
          type: "text",
          class: "path",
          value: target[key],
          required,
          spellcheck: "false",
          "aria-describedby": `${id}-hint`,
          oninput: (event) => (target[key] = event.target.value),
        }),
        h("button", { type: "button", id: `${id}-choose`, onclick: pick, "aria-label": `Choose: ${label}` }, "Choose"),
      ),
      hint,
    );
  }

  const fields = (redraw) => {
    const mlx = chosen.format === "mlx";
    return [
      field(
        "m-alias",
        "Alias",
        nameInput("m-alias", chosen.alias, alias === null, (event) => (chosen.alias = event.target.value)),
        alias === null ? `Your name for this model. ${NAME_HINT}` : "To rename it, register it again and delete this.",
      ),
      field(
        "m-format",
        "Format",
        h(
          "select",
          {
            id: "m-format",
            value: chosen.format,
            onchange: (event) => {
              chosen.format = event.target.value;
              redraw();
            },
          },
          h("option", { value: "gguf" }, "gguf"),
          h("option", { value: "mlx" }, "mlx"),
        ),
      ),
      pathField("m-model", mlx ? "Model folder" : "Model file", chosen, "model", redraw, {
        required: true,
        folders: mlx,
        hint: mlx ? "The folder with config.json, or with transformer and vae for some image models." : "For a split model, the first part.",
      }),
      (!mlx || chosen.projector) &&
        pathField("m-projector", "Projector", chosen, "projector", redraw, {
          hint: "Only for a model that reads images. Leave empty otherwise.",
        }),
      (!mlx || chosen.codec) &&
        pathField("m-codec", "Codec", chosen, "codec", redraw, {
          hint: "Only for a speech model on CrispASR that needs one, such as Qwen3-TTS. Leave empty otherwise.",
        }),
      h("h2", null, "Drafts"),
      h("p", { class: "hint" }, "Smaller models that speed this one up. Turn drafting on in a profile to use one. A Splash engine always drafts."),
      chosen.drafts.map((draft, index) =>
        h(
          "div",
          { class: "draft" },
          field(
            `d-${index}-name`,
            `Alias of draft ${index + 1}`,
            nameInput(`d-${index}-name`, draft.name, true, (event) => (draft.name = event.target.value)),
          ),
          pathField(`d-${index}-path`, mlx ? "Draft folder" : "Draft file", draft, "path", redraw, {
            required: true,
            folders: mlx,
            either: !mlx,
            hint: mlx ? undefined : "For Splash, the folder of the DFlash2 draft of the model's family.",
          }),
          h(
            "button",
            {
              type: "button",
              id: `d-${index}-remove`,
              onclick: () => {
                chosen.drafts.splice(index, 1);
                redraw();
                document.getElementById("d-add").focus();
              },
            },
            "Remove draft",
          ),
        ),
      ),
      h(
        "p",
        null,
        h(
          "button",
          {
            type: "button",
            id: "d-add",
            onclick: () => {
              chosen.drafts.push({ name: "", path: "" });
              redraw();
              document.getElementById(`d-${chosen.drafts.length - 1}-name`).focus();
            },
          },
          "Add a draft",
        ),
      ),
    ];
  };

  return [
    alias === null ? h("h1", { tabindex: "-1" }, "Register a model") : modelHeading(alias),
    one && now(one),
    form({
      context,
      section: "models",
      key: "models",
      what: { kind: "model", list: "models", isNew: alias === null },
      name: () => chosen.alias,
      fields,
      body: () => {
        if (new Set(chosen.drafts.map((draft) => draft.name)).size < chosen.drafts.length) {
          throw new Error("Two drafts have the same alias.");
        }
        return {
          format: chosen.format,
          files: {
            model: chosen.model.trim(),
            projector: chosen.projector.trim() || null,
            codec: chosen.codec.trim() || null,
          },
          drafts: Object.fromEntries(chosen.drafts.map((draft) => [draft.name, draft.path.trim()])),
        };
      },
      yes: "Save anyway",
      submit: alias === null ? "Register model" : "Save model",
      after: (result, saved) =>
        context.saved(result, `Saved model ${saved}.`, "good", alias === null ? editing("models", saved) : "#/models"),
      reopen: context.reopen,
    }),
    one && defaultForm(context, alias, one),
  ];
}

function catalogModelPage(context, alias, one) {
  const drafts = Object.entries(one.drafts);
  return [
    modelHeading(alias),
    now(one),
    filesOf(one),
    h("p", { class: "hint" }, `${one.format}, revision ${one.revision}`),
    h(
      "p",
      { class: "hint" },
      one.engines.length
        ? `The catalog lists it for ${one.engines.join(", ")}.`
        : "The catalog does not say which engines it works with.",
      one.suggested_engines.length > 0 && ` Suggested there: ${one.suggested_engines.join(", ")}.`,
      one.incompatible_engines.length > 0 &&
        ` Set to Denied there: ${one.incompatible_engines.join(", ")}.`,
    ),
    ...Object.entries(one.dependencies).map(([role, needed]) =>
      h("p", { class: "hint" }, `Always loaded with ${needed.alias} (${role}).`),
    ),
    h(
      "p",
      { class: "hint" },
      drafts.length
        ? `Drafts: ${drafts.map(draftInWords).join(", ")}`
        : "The catalog has matched no draft to it.",
    ),
    defaultForm(context, alias, one),
  ];
}

function draftInWords([name, draft]) {
  const ruledOut = draft.incompatible_engines;
  const about = [
    draft.engines.join(", "),
    ruledOut.length > 0 && `set to Denied: ${ruledOut.join(", ")}`,
  ].filter(Boolean);
  return about.length ? `${name} (${about.join("; ")})` : name;
}

function defaultForm(context, alias, model) {
  const { entries, host } = context.store;
  const existing = entries.model_defaults[alias];
  const chosen = { engine: existing?.engine ?? "" };
  const values = asText(existing?.profile);
  const body = () => ({ engine: chosen.engine || null, profile: asProfile(values) });
  const advice = contextAdvice(() => ({ ...body(), alias }));
  return h(
    "section",
    { class: "second" },
    h("h2", null, "Model default"),
    h("p", { class: "lead" }, "Used for requests by alias, and by workloads for what they leave empty."),
    form({
      context,
      section: "model-defaults",
      key: "model_defaults",
      what: { kind: "model default", list: "models", isNew: false },
      name: () => alias,
      fields: (redraw) => settingsFields({ host, model, fallback: undefined, values, chosen, redraw, advice }),
      body,
      yes: "Save anyway",
      submit: "Save model default",
      after: (result) => context.saved(result, `Saved the default of ${alias}.`, "good", "#/models"),
      reopen: context.reopen,
    }),
  );
}

// --- Backup ---

export function backupPage(context) {
  const parts = importForm({
    id: "import",
    label: "Exported file",
    send: async (body) => {
      const { version } = context.store.entries;
      const result = await edit("POST", "import", { version, body, yes: "Replace them" });
      if (!result) return;
      const names = Object.values(result.workloads).concat(Object.values(result.models));
      const off = names.filter((one) => one.reasons.length).length;
      const message = off ? `Imported. ${count(off, "entry", "entries")} cannot be served: see State.` : "Imported.";
      context.saved(result, message, off ? "attention" : "good", "#/workloads");
    },
    stale: ({ entries }) => (context.store.entries = entries),
  });
  const settings = importForm({
    id: "import-settings",
    label: "Exported settings",
    send: async (body) => {
      const { version } = context.store.settings;
      const result = await edit("PUT", "settings", { version, body, yes: "Import anyway" });
      if (result) context.settingsSaved(result, "Imported the settings. They count from now on.", "#/settings");
    },
    stale: ({ settings }) => (context.store.settings = settings),
  });
  return [
    h("h1", { tabindex: "-1" }, "Backup"),
    h("h2", null, "Models and workloads"),
    h("p", null, "One file with every registered model, model default and workload. It holds no model files and no keys."),
    h("p", null, h("a", { class: "button main", href: "/api/v1/export", download: "berth-export.json" }, "Export entries")),
    h("p", null, "An import replaces everything Berth has of these. Berth asks before it changes or removes anything."),
    parts,
    h("h2", null, "Settings"),
    h("p", null, "One file with what is on the Settings page. It holds no keys, and not what is only in the host config. An import that changes how Berth is reached is on trial for 5 minutes."),
    h(
      "p",
      null,
      h("a", { class: "button main", href: "/api/v1/settings/export", download: "berth-settings.json" }, "Export settings"),
    ),
    h("p", null, "An import replaces all of them at once."),
    settings,
  ];
}

function importForm({ id, label, send, stale }) {
  const trouble = h("div");
  const file = h("input", { type: "file", id, accept: "application/json,.json", required: true });
  const onsubmit = async (event) => {
    event.preventDefault();
    show(trouble);
    try {
      await send(await file.files[0].text());
    } catch (error) {
      const old = error.code === "stale_version";
      if (old) stale(error.data);
      const panel = problem(
        old ? new Error("Not imported: something was edited meanwhile. Import again to go on.") : error,
      );
      show(trouble, panel);
      panel.focus();
    }
  };
  return h(
    "form",
    { onsubmit },
    field(id, label, file),
    trouble,
    h("p", { class: "actions" }, h("button", { type: "submit" }, "Import")),
  );
}

// --- Pieces ---

const editing = (page, name) => `#/${page}/edit/${encodeURIComponent(name)}`;

const heading = (text, href, action) =>
  h("div", { class: "heading" }, h("h1", { tabindex: "-1" }, text), h("a", { id: "add", class: "button main", href }, action));

const deleteButton = (name, onclick) =>
  h("button", { type: "button", id: `delete-${name}`, "aria-label": `Delete ${name}`, onclick }, "Delete");

// Copies what a client puts into `model`. `place` is the id of the link that shows it.
const copyButton = (context, name, place) =>
  h(
    "button",
    {
      type: "button",
      id: `copy-${name}`,
      class: "copy",
      "aria-label": `Copy ${name}`,
      onclick: () => context.copy(name, document.getElementById(place)),
    },
    "Copy",
  );

// The phase of the load that a name has is in place of the button, with its id: so the focus stays
// there after a click. When neither is left, it goes to `next`, the name's link.
function loadButton(context, name, one, next) {
  const { loads, rejected } = context.store.state;
  const place = { id: `load-${name}`, "data-next": next };
  const its = loads.filter((load) => load.names.includes(name));
  const load = its.find((each) => each.phase !== "unloading") ?? its[0]; // the next one, if both are there
  // The class has the phase, so that a new one is a new element: with the focus on it, it is read out.
  if (load) return h("span", { ...place, class: `phase ${load.phase}`, tabindex: "-1" }, PHASES[load.phase]);
  if (!one.served || one.reasons.length || rejected[name]) return null;
  const onclick = () => context.load(name);
  return h("button", { ...place, type: "button", "aria-label": `Load ${name}`, onclick }, "Load");
}

// Only for chat, loaded or not: Berth loads the model first. While the name is measured, that stands
// in place of the button, as above.
function measureButton(context, name, one, next) {
  const { measurements, rejected } = context.store.state;
  const place = { id: `measure-${name}`, "data-next": next };
  if (measurements.running?.name === name) return h("span", { ...place, class: "phase", tabindex: "-1" }, "Measuring");
  if (one.served?.task !== "chat" || one.reasons.length || rejected[name]) return null;
  const onclick = () => context.measure(name);
  return h("button", { ...place, type: "button", "aria-label": `Measure ${name}`, onclick }, "Measure");
}

const reasonsOf = (one) => one.reasons.map((reason) => h("p", { class: "reason" }, `Unavailable: ${reason}`));

const now = (one) =>
  one.reasons.length
    ? h("div", { class: "notice bad" }, h("p", null, "This cannot be served now:"), list(one.reasons))
    : one.served && [
        h("p", { class: "lead" }, `Now: ${engineOf(one.served)}, ${served(one.served)}.`),
        one.served.next_engine &&
          h(
            "p",
            { class: "hint" },
            `It stays on ${one.served.engine} while it is loaded. After it is unloaded, it goes to ${one.served.next_engine}.`,
          ),
      ];

const gone = (what, name, page) => [
  h("h1", { tabindex: "-1" }, `No ${what} named ${name}`),
  h("p", null, h("a", { href: `#/${page}` }, `All ${page}`)),
];

// How values read on screen, in the words of the glossary (CONTEXT.md).

export function size(bytes) {
  return bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${Math.round(bytes / 1e6)} MB`;
}

export const sized = (one) => `${size(one.size_bytes)} ${one.size_stated ? "stated" : "estimated"}`;

export const measuredAt = ({ bytes, when }) =>
  `${size(bytes)} ${when === "now" ? "now" : "when it was loaded"}`;

export const count = (number, one, several = `${one}s`) =>
  `${number} ${number === 1 ? one : several}`;

export function duration(seconds) {
  if (seconds % 3600 === 0) return count(seconds / 3600, "hour");
  if (seconds % 60 === 0) return count(seconds / 60, "minute");
  return count(seconds, "second");
}

// A time that goes on. It is rounded, to 10 seconds and then to minutes, so that it seldom changes.
export function roughly(seconds) {
  const step = seconds < 60 ? 10 : 60;
  const near = step * Math.round(seconds / step);
  return near < 10 ? "less than 10 s" : units(near);
}

// A time that is over.
export const exactly = (seconds) =>
  seconds < 60 ? `${seconds.toFixed(1)} s` : units(Math.round(seconds));

// The same for a time that can be short: it never becomes 0.
export const precisely = (seconds) =>
  seconds < 1 ? `${Math.max(1, Math.round(seconds * 1000))} ms` : exactly(seconds);

export const speed = (perSecond) =>
  perSecond.toLocaleString("en", { maximumSignificantDigits: 3 });

export const sentence = (text) => `${text[0].toUpperCase()}${text.slice(1)}.`;

function units(seconds) {
  const [hours, minutes] = [Math.floor(seconds / 3600), Math.floor((seconds % 3600) / 60)];
  const parts = [hours && `${hours} h`, minutes && `${minutes} min`, seconds % 60 && `${seconds % 60} s`];
  return parts.filter(Boolean).join(" ");
}

export const tokens = (number) => `${number.toLocaleString("en")} tokens`;

export const clock = (iso) => new Date(iso).toLocaleTimeString();

// With the date when it is not today's.
export function dated(iso) {
  const at = new Date(iso);
  const today = at.toDateString() === new Date().toDateString();
  return today ? clock(iso) : at.toLocaleString();
}

// The engine of a name, and that the catalog's suggestion chose it.
export const engineOf = (one) =>
  one.engine_from === "catalog" ? `${one.engine} (suggested in the catalog)` : one.engine;

// How a load says that it is kept without requests. Nothing for `no`.
export const KEPT = { when_possible: "kept loaded when possible", always: "resident" };

export const KEEP_LOADED = { no: "no", when_possible: "when possible", always: "always" };

// What a request for a name gets, in one line.
export function served(one) {
  return [
    one.task,
    one.context_length ? tokens(one.context_length) : one.context?.set_by === "load" && "context length picked by the engine",
    `${count(one.parallel, "request")} at once`,
    one.drafting && `draft ${one.draft}`,
    one.on_demand_bytes > 0
      ? `${sized(one)}, without ${size(one.on_demand_bytes)} that the engine reads from the file`
      : sized(one),
    Object.keys(one.options).length > 0 && `with ${Object.entries(one.options).map(([name, value]) => (value === false ? `${name} off` : name)).join(", ")}`,
    one.custom_options.length > 0 && `custom options from the host: ${one.custom_options.join(", ")}`,
    KEPT[one.keep_loaded] ?? `unloads after ${duration(one.idle_unload_s)} idle`,
  ]
    .filter(Boolean)
    .join(", ");
}

export const SETTINGS = {
  task: { label: "Task", hint: "What requests the model answers." },
  context_length: { label: "Context length", hint: "Tokens for one request, prompt and answer." },
  parallel: { label: "Requests at once", hint: "More than this wait in the queue." },
  drafting: { label: "Drafting", hint: "Use a draft model to answer faster." },
  draft: { label: "Draft", hint: "Needed when the model has several. A single one is filled in when you save." },
  gpu_layers: { label: "GPU layers", hint: "A whole number, or all." },
  idle_unload_s: { label: "Idle unload time", hint: "Seconds without a request, then unloaded. Only counts when the model is not kept loaded." },
  keep_loaded: {
    label: "Keep loaded",
    hint: "always makes the model resident: loaded when Berth starts and never unloaded for others, which get only the memory it leaves. when possible loads it when Berth starts if there is room, unloads it last when others need its memory, and loads it again once there is room.",
  },
  memory_gb: {
    label: "Memory size",
    hint: "GB for the whole load. Left empty, Berth estimates it from the files.",
  },
  prompt_cache: {
    label: "Prompt cache on disk",
    hint: "persistent keeps prompts and replies on this computer's disk, unencrypted, also after the model is unloaded. session keeps what is computed from them, without the text, while the model is loaded. off keeps nothing. It can only be lower than the engine's.",
  },
  options: {
    label: "Engine options",
    hint: "Options of the engine's own, one on each line, as name = value. A name alone turns one on, and = false turns one off, also one from the model default.",
  },
};

export const SECTIONS = {
  models: "Models",
  model_defaults: "Model defaults",
  workloads: "Workloads",
};

// The settings that Berth keeps itself.

import { edit, field, problem, stalePanel } from "./entries.js";
import { ask, h, list, show } from "./dom.js";

const engineOf = (format) => `models.default_engine.${format}`;

const FIELDS = [
  ["Memory", [
    ["memory.budget_gb", "Memory budget", "GB that the loaded models may use together, on all engines. When it is lowered, idle models are unloaded until the rest fits. A resident model and one with a running request stay.", { required: true }],
    ["memory.keep_free_gb", "Free memory to keep", "GB of the host's memory that loading a model must leave free, whoever uses the rest. When less has been free for as long as \"Wait for free memory\" says, idle models are unloaded one at a time. Left empty, Berth goes by the budget alone.", {}],
  ]],
  ["Requests", [
    ["hold_s", "Hold limit", "Seconds that a request waits for its model before it is refused. It counts for requests that come after the change.", { required: true }],
    ["drain_after_s", "Wait for free memory", "Seconds that free memory has to stay low before an idle model is unloaded for it. Also how long there has to be room before a model that is kept loaded when possible comes back. For a request that needs the room of a busy model, that one is drained at once.", { required: true }],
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

const ADDRESSES = ["listen", "public_url", "trusted_proxies", "ui"];
const UI = { true: "On", false: "Off: the management API alone" };

const asLines = (text) => text.split("\n").map((one) => one.trim()).filter(Boolean);

const PROVIDER = [
  ["issuer", "Provider's address", "The issuer, as the provider names itself, with https. Left empty with the two below, signing in takes the admin key."],
  ["client_id", "Client ID", "The one that the provider has for Berth. The client secret is on the Keys page."],
  ["allowed_group", "Group", "Who is in this group at the provider may do everything here, as with the admin key. Nobody else can sign in this way."],
  ["groups_claim", "Claim with the groups", "Where the provider says which groups somebody is in."],
  ["scopes", "Scopes", "What Berth asks the provider for, with a space between them. Some need one more before they say the groups."],
];

const flat = ({ memory, model_list: listed, models, catalog, engines, trusted_proxies: proxies, openid_connect: provider, ...rest }) => ({
  ...rest,
  trusted_proxies: proxies.join("\n"),
  "openid_connect.issuer": provider?.issuer,
  "openid_connect.client_id": provider?.client_id,
  "openid_connect.allowed_group": provider?.allowed_group,
  "openid_connect.groups_claim": provider?.groups_claim ?? "groups",
  "openid_connect.scopes": (provider?.scopes ?? ["openid", "profile"]).join(" "),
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

// `fixed` is what the host config has. The page shows that, and sends back what Berth keeps itself.
function given(form, formats, engines, fixed, kept) {
  const text = (name) => form.elements[name].value.trim();
  const isTrue = (name) => form.elements[name].value === "true";
  const number = (name) => (form.elements[name].value.trim() === "" ? null : Number(form.elements[name].value));
  return {
    memory: { budget_gb: number("memory.budget_gb"), keep_free_gb: number("memory.keep_free_gb") },
    hold_s: number("hold_s"),
    drain_after_s: number("drain_after_s"),
    log_level: form.elements.log_level.value,
    model_list: {
      hide_without_workload: isTrue("model_list.hide_without_workload"),
      hide_unservable: isTrue("model_list.hide_unservable"),
    },
    models: {
      source: form.elements["models.source"].value,
      folders: asLines(text("models.folders")),
      default_engine: Object.fromEntries(
        formats.map((format) => [format, form.elements[engineOf(format)].value]).filter(([, engine]) => engine),
      ),
    },
    catalog: { url: text("catalog.url") || null, inventory_poll_s: number("catalog.inventory_poll_s") },
    hooks_listen: text("hooks_listen") || null,
    usage_keep_days: number("usage_keep_days"),
    listen: text("listen"),
    public_url: text("public_url") || null,
    trusted_proxies: asLines(text("trusted_proxies")),
    ui: isTrue("ui"),
    openid_connect: fixed ? kept : ["issuer", "client_id", "allowed_group"].some((name) => text(`openid_connect.${name}`))
      ? {
          ...Object.fromEntries(PROVIDER.map(([name]) => [name, text(`openid_connect.${name}`)])),
          scopes: text("openid_connect.scopes").split(/\s+/).filter(Boolean),
        }
      : null,
    engines, // they have a page of their own
  };
}

const LATER = {
  "models.source": "The source of the models",
  usage_keep_days: "How long the usage totals are kept",
};
const later = (names) => names.map((name) => LATER[name] ?? name).join(" and ");

// A new address can close this very page, so nobody makes one by accident.
const sureOf = (before, after) =>
  ask({
    title: "Change how Berth is reached?",
    body: h(
      "div",
      null,
      h(
        "ul",
        null,
        ADDRESSES.filter((name) => String(before[name]) !== String(after[name])).map((name) =>
          h("li", null, `${name}: ${String(after[name] ?? "") || "none"}`),
        ),
      ),
      after.ui
        ? h("p", null, "The change counts at once. Then sign in with it within 5 minutes. If nobody does, Berth goes back to how it is reached now.")
        : h("p", null, "Confirm it within 5 minutes with the admin key and a request to the management API: POST /api/v1/settings/addresses/keep. Without that, Berth goes back to how it is reached now. Only the API can turn the web UI on again, or a command on the host."),
    ),
    yes: "Change it",
    danger: true,
  });

export function settingsPage(context) {
  let opened = context.store.settings;
  const fixed = opened.from_host_config.openid_connect;
  const values = flat({ ...opened.settings, openid_connect: fixed ?? opened.settings.openid_connect });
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

  const redirect = `${opened.settings.public_url ?? location.origin}/api/v1/session/openid-connect`;

  const send = async (event) => {
    event?.preventDefault();
    show(trouble);
    const body = given(form, formats, opened.settings.engines, fixed, opened.settings.openid_connect);
    if (ADDRESSES.some((name) => String(body[name]) !== String(opened.settings[name])) && !(await sureOf(opened.settings, body))) return;
    try {
      const saved = await edit("PUT", "settings", { version: opened.version, body, yes: "Save anyway" });
      if (saved) {
        const waits = saved.after_restart;
        context.settingsSaved(saved, waits.length ? `Saved the settings. ${later(waits)} changes when Berth is restarted, the rest now.` : "Saved the settings. They count from now on.");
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
      h("h2", null, "Usage totals"),
      field("usage_keep_days", "Days to keep them", control("usage_keep_days", { step: 1, max: 36500, required: true }), "Older totals are deleted. With 0, Berth keeps none and leaves the file as it is. A change counts after Berth is restarted."),
      h("h2", null, "How Berth is reached"),
      h("p", { class: "hint" }, "A change here is on trial for 5 minutes. It stays when somebody signs in with it, and is undone when nobody does."),
      field("listen", "Address and port", line("listen", { required: true }), "Where Berth listens for clients and browsers. 127.0.0.1:8080 is this computer only, and 0.0.0.0:8080 every network it is in. Clients with the old address have to change it."),
      field("public_url", "Public URL", line("public_url", {}), "The address that browsers open this page at, when a reverse proxy is before Berth, with https before the name. With it, no other address can sign in. Left empty, Berth goes by what the browser says."),
      field(
        "trusted_proxies",
        "Trusted proxies",
        h("textarea", { id: "trusted_proxies", name: "trusted_proxies", rows: 2, spellcheck: "false", autocapitalize: "off", autocomplete: "off", "aria-describedby": "trusted_proxies-hint" }, values.trusted_proxies),
        "One address or network in each line. Berth believes these proxies when they say how the browser reached them.",
      ),
      field("ui", "Web UI", choice("ui", UI), "Without it there are no pages and nobody can sign in. The management API goes on with the admin key."),
      h("h2", null, "Signing in with OpenID Connect"),
      h("p", { class: "hint" }, `People can sign in here with a provider such as Authentik or Keycloak. The admin key goes on working. A change here signs out who came in this way. Give the provider this redirect address: ${redirect}`),
      fixed && h("p", { class: "notice" }, "These are set in the host config, and can be changed only there. A change counts after Berth is restarted."),
      PROVIDER.map(([name, label, hint]) => field(`openid_connect.${name}`, label, line(`openid_connect.${name}`, { readonly: Boolean(fixed) }), hint)),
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
      h("div", { class: "notice attention" }, h("p", null, `${later(opened.after_restart)} changes when Berth is restarted.${opened.after_restart.includes("models.source") ? ` Until then Berth uses the ${running} source.` : ""}`)),
    h("p", null, "A change counts at once, unless its setting says otherwise. The engines and the keys have pages of their own. The programs that engines start from and the file of the admin key are in the host config."),
    form,
  ];
}

// The page: signing in, which part is shown, and keeping it current.

import { call, whenSignedOut } from "./api.js";
import { ask, copied, h, refreshed, show } from "./dom.js";
import { backupPage, modelPage, modelsPage, workloadPage, workloadsPage } from "./entries.js";
import { enginePage, enginesPage } from "./engines.js";
import { measurementsPage } from "./measurements.js";
import { forgetKeys, keysPage, keysPageLeft } from "./keys.js";
import { settingsPage } from "./settings.js";
import { RECENT, actOn, statePage } from "./state.js";
import { USAGE_CHOICE, readUsage, usagePage } from "./usage.js";
import { clock } from "./words.js";

const STATE_EVERY_MS = 2000;
const FILES_EVERY_MS = 30000; // Reading the entries makes Berth look at the model files again.
const USAGE_EVERY_MS = 30000; // Berth writes its totals to disk before it answers.

const at = (id) => document.getElementById(id);
const nothing = () => ({
  ...{ host: null, state: null, entries: null, settings: null, keys: null, searches: {} },
  ...{ requests: null, usage: null, usageChoice: USAGE_CHOICE },
});
const store = nothing(); // `searches`: what the user looks for, by page
let shown = ""; // what the page was last drawn from
let entriesAt = 0;
let entriesFrom; // the time of the catalog's list they were read with
let hostFrom; // the version of the settings that store.host was read with
let usageAt = 0;
let timer;
let running = 0;

// --- Pages ---

const context = {
  store,
  saved(entries, message, look = "good", go = null) {
    store.entries = entries;
    say(message, look);
    if (go && location.hash !== go) {
      keepMessage = true;
      location.hash = go;
    } else {
      open();
    }
  },
  settingsSaved(settings, message, go = null) {
    store.settings = settings;
    entriesAt = 0; // which names can be served may have changed too
    say(message);
    if (go && location.hash !== go) {
      keepMessage = true;
      location.hash = go;
    } else {
      open();
      refresh();
    }
  },
  keysSaved(keys, message, look = "good") {
    store.keys = keys;
    say(message, look);
    open();
    refresh();
  },
  failed: (error) => say(error.message, "bad"),
  reopen: () => open(),
  async load(name) {
    try {
      const { phase } = await call("POST", "loads", { body: { model: name } });
      const isThere = ["loaded", "unknown"].includes(phase); // since the page was drawn
      say(isThere ? `${name} is loaded already.` : `The load of ${name} has begun.`, "good", "State");
    } catch (error) {
      say(error.message, "bad", "State");
    }
    refresh();
  },
  async measure(name) {
    try {
      await call("POST", "measurements", { body: { model: name } });
      say(`The measurement of ${name} has begun.`, "good", "Measurements");
    } catch (error) {
      say(error.message, "bad", "Measurements");
    }
    refresh();
  },
  // `what` stands for a text that no message may hold.
  async copy(name, shownIn, what = name) {
    const done = await copied(name, shownIn);
    if (done) say(`Copied ${what}.`);
    else say(`The browser does not let this page copy. Select ${what} and copy it yourself.`, "bad");
    at("said").classList.add("in-view"); // as for a load
    return done;
  },
  search(page, given) {
    store.searches[page] = { ...store.searches[page], ...given };
    draw();
  },
  chooseUsage(given) {
    store.usageChoice = { ...store.usageChoice, ...given };
    usageAt = 0;
    draw();
    refresh();
  },
};

function page() {
  const [name, action, ...rest] = location.hash.replace(/^#\//, "").split("/");
  let entry;
  try {
    entry = decodeURIComponent(rest.join("/"));
  } catch {
    entry = "";
  }
  const pages = { workloads: [workloadsPage, workloadPage], models: [modelsPage, modelPage], engines: [enginesPage, enginePage] };
  if (Object.hasOwn(pages, name)) {
    const [all, one] = pages[name];
    if (action === "new") return { name, draw: () => one(context, null, entry) };
    if (action === "edit") return { name, draw: () => one(context, entry) };
    return { name, live: true, draw: () => all(context) };
  }
  if (name === "usage") return { name, live: true, draw: () => usagePage(store, context.chooseUsage) };
  if (name === "measurements") return { name, live: true, draw: () => measurementsPage(store, act) };
  if (name === "settings") return { name, draw: () => settingsPage(context) };
  if (name === "keys") return { name, draw: () => keysPage(context) };
  if (name === "backup") return { name, draw: () => backupPage(context) };
  return { name: "state", live: true, draw: () => statePage(store, act, endReservation) };
}

function open() {
  shown = "";
  draw();
  at("main").querySelector("h1")?.focus({ preventScroll: true });
  window.scrollTo(0, 0);
}

function draw() {
  if (!store.entries || !store.state) return;
  const { host, berth_version: version } = store.host;
  // Also over a form, which is not drawn again: Berth may have been updated meanwhile.
  at("host").textContent = `on ${host}`;
  at("version").textContent = version;
  const current = page();
  // A form is drawn once: what the user has typed must not go.
  const from = current.live ? JSON.stringify(store) : location.hash;
  if (from === shown) return;
  (shown ? refreshed : show)(at("main"), current.draw());
  shown = from;
  document.title = `${at("main").querySelector("h1")?.textContent ?? "Berth"} - Berth on ${host}`;
  for (const link of at("nav").children) {
    const here = link.getAttribute("href") === `#/${current.name}`;
    here ? link.setAttribute("aria-current", "page") : link.removeAttribute("aria-current");
  }
}

let keepMessage = false;
window.addEventListener("hashchange", () => {
  if (!keepMessage) say("");
  keepMessage = false;
  keysPageLeft();
  open();
  entriesAt = 0;
  usageAt = 0;
  refresh();
});

// `page`: where to see what comes of something that was asked for anywhere in a long list. The
// message then stays in view, with the way there.
function say(message, look = "good", page = null) {
  const link = page ? [" ", h("a", { href: `#/${page.toLowerCase()}` }, `Go to ${page}`)] : [];
  at("said").replaceChildren(message, ...link);
  at("said").className = `notice ${look}${page ? " in-view" : ""}`;
  at("said").hidden = !message;
}

async function attempt(done) {
  try {
    await done;
    say("");
  } catch (error) {
    say(error.message, "bad");
    at("said").classList.add("in-view"); // the button may be far down the page
  }
  refresh();
}

const act = (one, what, send = actOn) => attempt(send(one, what));

async function endReservation(holder) {
  const sure = await ask({
    title: "End the reservation?",
    body: h("p", null, `Other requests are answered again at once, also while ${holder} is still at work.`),
    yes: "End reservation",
    no: "Keep it",
  });
  if (sure) attempt(call("DELETE", "reservation"));
}

// --- Keeping current ---

async function refresh() {
  clearTimeout(timer);
  const mine = ++running;
  try {
    const state = await call("GET", "state");
    if (!store.host || hostFrom !== state.settings_version) {
      store.host = await call("GET", "host"); // it has some of the settings
      hostFrom = state.settings_version;
    }
    let entries = store.entries;
    const listed = state.catalog?.inventory_at; // the catalog's models are among the entries
    const old = Date.now() - entriesAt > FILES_EVERY_MS || listed !== entriesFrom;
    if (state.version !== entries?.version || old) {
      const asked = Date.now();
      entries = await call("GET", "entries");
      entriesAt = asked;
      entriesFrom = listed;
    }
    let settings = store.settings;
    // The end of a trial of new addresses need not change the version.
    if (state.settings_version !== settings?.version || settings.on_trial) settings = await call("GET", "settings");
    let keys = store.keys;
    if (state.keys_version !== keys?.version) keys = await call("GET", "keys");
    const { name } = page(); // some things only one page shows
    let { requests, usage } = store;
    if (name === "state") ({ requests } = await call("GET", "requests", { query: { limit: RECENT } }));
    const asked = Date.now();
    const readsUsage = name === "usage" && asked - usageAt > USAGE_EVERY_MS;
    if (readsUsage) usage = await readUsage(store.usageChoice);
    if (mine !== running) return; // a later one is under way
    if (readsUsage) usageAt = asked;
    store.requests = requests;
    store.usage = usage;
    store.keys = keys;
    store.settings = settings;
    store.state = state;
    store.entries = entries;
    at("connection").hidden = true;
    signedIn(true);
    showTrial(settings.on_trial, settings.settings);
    draw();
  } catch (error) {
    if (mine !== running) return;
    if (error.status === 401) return; // the sign-in question is open
    const since = store.state ? ` This is how it was at ${lastSeen}.` : "";
    at("connection").textContent = error.message + since;
    at("connection").hidden = false;
  }
  if (mine === running) {
    if (at("connection").hidden) lastSeen = clock(new Date().toISOString());
    if (!document.hidden) timer = setTimeout(refresh, STATE_EVERY_MS);
  }
}
let lastSeen = "";

window.addEventListener("pagehide", forgetKeys); // a browser may show the page again as it was

document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
});

// --- New addresses on trial ---

let trialShown = "";
// On every page, as the time runs out on every page. Drawn only when it changes, so that the
// button keeps the focus.
function showTrial(trial, settings) {
  const from = JSON.stringify([trial, trial && settings.listen, trial && settings.public_url]);
  if (from === trialShown) return;
  trialShown = from;
  at("trial").hidden = !trial;
  if (!trial) return show(at("trial"));
  const where = settings.public_url ?? settings.listen;
  show(
    at("trial"),
    h("p", null, `On trial until ${clock(trial.until)}: ${trial.settings.join(", ")}. Then Berth goes back to how it was reached before.`),
    settings.ui
      ? [
          h("p", null, `To keep the change, open Berth at ${where} and sign in, or choose Keep there.`),
          h("p", { class: "actions" }, h("button", { type: "button", id: "keep-addresses", class: "main", onclick: keepAddresses }, "Keep")),
        ]
      : h("p", null, "To keep the web UI off, send POST /api/v1/settings/addresses/keep with the admin key."),
  );
}

async function keepAddresses() {
  try {
    store.settings = await call("POST", "settings/addresses/keep");
    say("Kept. Berth is reached this way from now on.");
  } catch (error) {
    const here = error.code === "not_reached_by_them";
    say(here ? "This page is not open at the new address, so it does not show that it works. Open Berth there." : error.message, "bad");
  }
  refresh();
}

// --- Signing in and out ---

let whoFor = null; // the page asks once after each sign-in who it was
function signedIn(yes) {
  if (yes && !whoFor) {
    whoFor = call("GET", "session").then(({ name }) => (at("who").textContent = name ?? ""), () => (whoFor = null));
  } else if (!yes) {
    whoFor = null;
    at("who").textContent = "";
  }
  at("nav").hidden = !yes;
  at("sign-out").hidden = !yes;
}

at("sign-out").addEventListener("click", async () => {
  try {
    await call("DELETE", "session");
  } catch (error) {
    if (error.status !== 401) return say(error.message, "bad");
  }
  Object.assign(store, nothing());
  show(at("main"));
  showTrial(null);
  say("");
  shown = at("host").textContent = at("version").textContent = "";
  document.title = "Berth";
  signedIn(false);
  askForKey();
});

whenSignedOut(askForKey);

let asking = false;
// In front of the page rather than in place of it, so that a form survives the end of a session.
function askForKey() {
  forgetKeys();
  if (asking) return;
  asking = true;
  running++;
  clearTimeout(timer);
  let done = false;
  const trouble = h("div", { role: "alert" });
  // It has no name, so that no browser ever puts it into an address.
  const key = h("input", { id: "key", type: "password", required: true, autocomplete: "off", autofocus: true });
  const submit = async (event) => {
    event.preventDefault();
    const given = key.value.trim();
    key.value = "";
    show(trouble);
    try {
      if (/[^\x21-\x7e]/.test(given)) throw new Error("That is not a key: it holds a space or a special character.");
      await call("POST", "session", { key: given });
      // Asked again, because Berth ends every session when it restarts, and may be another version.
      store.host = await call("GET", "host").catch((error) => {
        throw error.status === 401
          ? new Error("The browser did not keep the session cookie. Allow cookies for this address.")
          : error;
      });
      done = true;
      whoFor = null; // it may be somebody else now
      dialog.close();
    } catch (error) {
      show(trouble, whyNot(error));
      key.focus();
    }
  };
  const provider = h("div");
  const cameBack = whyNotSignedIn();
  if (cameBack) show(trouble, cameBack);
  call("GET", "session").then(({ openid_connect: there }) => there && show(provider, withProvider(trouble)), () => {});
  const dialog = h(
    "dialog",
    {
      "aria-labelledby": "sign-in-title",
      oncancel: (event) => event.preventDefault(),
      onclose: () => {
        if (!done) return dialog.showModal(); // there is nothing to go back to
        dialog.remove();
        asking = false;
        signedIn(true);
        refresh();
      },
    },
    h("h2", { id: "sign-in-title" }, "Sign in to Berth"),
    provider,
    h(
      "form",
      { onsubmit: submit },
      h("div", { class: "field" }, h("label", { for: "key" }, "Admin key"), key),
      trouble,
      h("p", { class: "actions" }, h("button", { type: "submit", class: "main" }, "Sign in")),
    ),
  );
  document.body.append(dialog);
  dialog.showModal();
}

// What Berth sends the browser back with when a sign-in at the provider came to nothing.
const NOT_SIGNED_IN = {
  not_in_the_group: "The provider knows you, but you are not in the group that may use Berth.",
  not_signed_in: "The provider did not sign you in.",
  not_begun_here: "This sign-in took too long, or was not begun in this browser. Try again.",
  not_set_up: "Signing in with OpenID Connect is not set up.",
  provider_away: "The sign-in provider does not answer. The admin key still works.",
  provider_refuses: "The sign-in provider refused Berth's request. Berth's log says which. The admin key still works.",
  provider_unusable: "Berth cannot use what the sign-in provider answered. Its log says why. The admin key still works.",
};

function whyNotSignedIn() {
  const [, reason] = location.hash.match(/^#\/sign-in\/([a-z_]+)$/) ?? [];
  if (!reason) return null;
  history.replaceState(null, "", "#/state");
  return h("p", { class: "notice bad" }, Object.hasOwn(NOT_SIGNED_IN, reason) ? NOT_SIGNED_IN[reason] : "Signing in did not work.");
}

function withProvider(trouble) {
  const go = async () => {
    show(trouble);
    try {
      const { url } = await call("POST", "session/openid-connect", { query: { page: location.hash.slice(1) } });
      location.assign(url);
    } catch (error) {
      const text = Object.hasOwn(NOT_SIGNED_IN, error.code ?? "") && NOT_SIGNED_IN[error.code];
      show(trouble, text ? h("p", { class: "notice bad" }, text) : whyNot(error));
    }
  };
  return [
    h("p", { class: "actions" }, h("button", { type: "button", id: "with-provider", class: "main", onclick: go }, "Sign in with OpenID Connect")),
    store.state && h("p", { class: "hint" }, "This leaves the page: what you have typed and not saved is lost."),
    h("p", null, "Or with the admin key:"),
  ];
}

function whyNot(error) {
  if (error.code === "cross_site") {
    return h(
      "div",
      { class: "notice bad" },
      h("p", null, `Berth does not accept signing in at ${location.origin}.`),
      h(
        "p",
        null,
        "Open this page at the public URL of the settings. If this is that address, the public URL " +
          "or the trusted proxies are wrong. The command berth settings on the host shows them, " +
          "and can reset them.",
      ),
    );
  }
  const text = error.code === "invalid_api_key" ? "That is not the admin key." : error.message;
  return h("p", { class: "notice bad" }, text);
}

refresh();

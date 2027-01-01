// The Keys page: who may ask Berth, and the keys that Berth sends. Berth never gives a key back, so the
// page shows only that there is one, and since when.

import { call } from "./api.js";
import { ask, h, list, show } from "./dom.js";
import { field, problem } from "./entries.js";
import { dated } from "./words.js";

// The keys that this page has made, for one visit to it. They are here, in memory, and in the fields
// that show them, and nowhere else.
const newVisit = () => ({
  drafts: new Map(), // by the id of the form: a key that is not saved yet, and a client typed with it
  saved: [], // those that Berth has now, with their path in the management API
});
let visit = newVisit();
let forgetting = []; // what takes the keys off the page as it was drawn last

export function keysPageLeft() {
  visit = newVisit();
  forgetting = [];
}

// The page may stay open: behind the question to sign in, or kept by the browser to go back to.
export function forgetKeys() {
  visit = newVisit();
  for (const forget of forgetting) forget();
}

// `crypto.getRandomValues` is there over plain HTTP too, unlike the rest of `crypto`.
function newKey() {
  const bytes = crypto.getRandomValues(new Uint8Array(32));
  const text = btoa(String.fromCharCode(...bytes));
  return `berth-${text.replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "")}`;
}

async function copyKey(context, field) {
  if (await context.copy(field.value, field, "the key")) return;
  field.focus();
  field.select();
}

const nameOf = (one) => one.client ?? "Unnamed";
const since = (key) => `Set ${dated(key.set_at)}.`;

export function keysPage(context) {
  const { keys } = context.store;
  forgetting = [];

  // The page shows what has changed meanwhile. What was typed is gone: it may not fit that any more.
  // A generated key stays, because it may have been copied already. `id` is that of the form.
  const send = async (method, path, body, message, id) => {
    const mine = visit; // once the page is left, what is put in here is never shown
    const made = mine.drafts.get(id)?.key;
    try {
      const now = await call(method, `keys/${path}`, { query: { version: keys.version }, body });
      if (method === "DELETE" || body.key) mine.saved = mine.saved.filter((one) => one.path !== path); // it is of no use now
      if (made) {
        const added = now.inference.find((one) => !keys.inference.some(({ id }) => id === one.id));
        mine.saved.unshift({ path: added ? `inference/${added.id}` : path, key: made });
      }
      mine.drafts.delete(id);
      context.keysSaved(now, message);
    } catch (error) {
      if (error.code !== "stale_version") throw error;
      context.keysSaved(error.data.keys, "Not saved: a key was changed since you opened this page. These are the current keys.", "attention");
    }
  };

  const remove = (id, path, title, question, message) =>
    h(
      "button",
      {
        type: "button",
        id: `${id}-remove`,
        "aria-label": title,
        onclick: async () => {
          if (!(await ask({ title: `${title}?`, body: h("p", null, question), yes: "Remove", danger: true }))) return;
          await send("DELETE", path, undefined, message).catch(context.failed);
        },
      },
      "Remove",
    );

  // A key that is there, with a form in place of its buttons once it is to be changed.
  const present = ({ id, title, key, change, form, removal }) => {
    const place = h("div");
    const open = () =>
      show(place, form(() => {
        show(place, buttons());
        document.getElementById(`${id}-change`).focus();
      }));
    const buttons = () =>
      h(
        "p",
        { class: "actions" },
        h("button", { type: "button", id: `${id}-change`, "aria-label": `${change} ${title}`, onclick: () => {
          open();
          place.querySelector("input").focus();
        } }, change),
        removal,
      );
    if (visit.drafts.has(id)) open();
    else show(place, buttons());
    return h("section", { class: "key", "aria-label": title }, h("h3", null, title), h("p", { class: "hint" }, since(key)), place);
  };

  const inference = (one) => {
    const id = `key-${one.id}`;
    const path = `inference/${one.id}`;
    return present({
      id,
      title: nameOf(one),
      key: one,
      change: "Change",
      form: (cancel) =>
        keyForm({
          context,
          id,
          generates: "when asked",
          client: one.client ?? "",
          optional: "Leave it empty to change only the name. A new key replaces the old one at once.",
          yes: "Save",
          cancel,
          send: (body) => send("PUT", path, body, "Saved the inference key.", id),
        }),
      removal: remove(
        id,
        path,
        `Remove the key of ${nameOf(one)}`,
        "Whoever uses this key is refused from then on. Requests that are running finish.",
        "Removed the inference key.",
      ),
    });
  };

  const sent = ({ id, path, what, key, question, generates }) => {
    const save = (cancel) =>
      keyForm({ context, id, generates, yes: "Save", cancel, send: (body) => send("PUT", path, body, `Saved the ${what}.`, id) });
    if (!key) return save();
    return present({
      id,
      title: what[0].toUpperCase() + what.slice(1),
      key,
      change: "Replace",
      form: save,
      removal: remove(id, path, `Remove the ${what}`, question, `Removed the ${what}.`),
    });
  };

  const savedKeys = h("div");
  const drawSaved = () => show(savedKeys, visit.saved.map((one) => savedKey(context, one, drawSaved)));
  drawSaved();
  forgetting.push(drawSaved);

  return [
    h("h1", { tabindex: "-1" }, "Keys"),
    savedKeys,
    keys.problems.length > 0 && h("div", { class: "notice bad" }, list(keys.problems)),
    h(
      "p",
      null,
      "A change counts at once. Berth never shows a key again, but for one that it has just generated here, and no export has one. The admin key is not here: it stays in its file on the inference host.",
    ),
    h("h2", null, "Inference keys"),
    h("p", null, "Each lets a client use the models. Give every client a key of its own, so that one can be taken back alone."),
    keys.inference.length ? keys.inference.map(inference) : h("p", null, "There is none, so no client can use Berth."),
    h(
      "section",
      { class: "key", "aria-label": "Add an inference key" },
      h("h3", null, "Add an inference key"),
      keyForm({
        context,
        id: "key-new",
        generates: "at once",
        client: "",
        yes: "Add key",
        send: (body) => send("POST", "inference", body, "Added the inference key.", "key-new"),
      }),
    ),
    h("h2", null, "Catalog"),
    h("p", null, "The token that Berth and the catalog show each other. The catalog's agent needs the same one."),
    sent({
      id: "key-catalog",
      path: "catalog",
      what: "catalog's token",
      generates: "when asked",
      key: keys.catalog,
      question: "With the catalog as the source, Berth and the catalog can then not ask each other anything. Models that are loaded go on.",
    }),
    h("h2", null, "OpenID Connect"),
    h("p", null, "The client secret that the sign-in provider has for Berth. The provider itself is on the Settings page."),
    keys.from_host_config.includes("openid_connect") &&
      h("p", { class: "notice" }, "The client secret comes from a file that the host config names, and can be changed only there. A change counts after Berth is restarted.", keys.openid_connect && " The one below is not used."),
    (keys.openid_connect || !keys.from_host_config.includes("openid_connect")) && sent({
      id: "key-openid-connect",
      path: "openid-connect",
      what: "client secret",
      key: keys.openid_connect,
      question: "Nobody can sign in with the provider then, and who has is signed out. The admin key goes on working.",
    }),
    Object.keys(keys.engines).length > 0 && [
      h("h2", null, "Engines"),
      h("p", null, "The admin key of each oMLX. Berth needs it to load models there."),
      Object.entries(keys.engines).map(([name, key], i) => [
        !key && h("h3", null, name),
        sent({
          id: `key-engine-${i}`,
          path: `engines/${encodeURIComponent(name)}`,
          what: `key of ${name}`,
          key,
          question: "An oMLX that asks for a key then refuses Berth, and its models cannot be used.",
        }),
      ]),
    ],
  ];
}

// A generated key that Berth has now. It stays until it is dismissed or the page is left.
function savedKey(context, one, redraw) {
  const id = `saved-${one.path}`;
  const client = context.store.keys.inference.find((other) => one.path === `inference/${other.id}`)?.client;
  const what = one.path === "catalog" ? "The catalog's new token" : client ? `The new key of ${client}` : "The new inference key";
  const key = h("input", {
    id,
    type: "text",
    class: "path",
    readonly: true,
    autocomplete: "off",
    spellcheck: "false",
    value: one.key,
    onfocus: () => key.select(),
    "aria-describedby": `${id}-hint`,
  });
  const dismiss = () => {
    visit.saved = visit.saved.filter((other) => other !== one);
    redraw();
    document.querySelector("#main h1").focus({ preventScroll: true });
  };
  return h(
    "section",
    { class: "notice attention", "aria-label": what },
    field(id, what, key, "Copy it now, if you have not. Berth cannot show it again once you dismiss it or leave this page."),
    h(
      "p",
      { class: "actions" },
      h("button", { type: "button", class: "main", "aria-label": `Copy: ${what}`, onclick: () => copyKey(context, key) }, "Copy"),
      h("button", { type: "button", "aria-label": `Dismiss: ${what}`, onclick: dismiss }, "Dismiss"),
    ),
  );
}

const ONCE = "Copy this key now: Berth cannot show it again once it is gone from this page.";
const GONE = "The generated key is gone, because the session ended or the page was left.";

// What is wrong with the name of a client, as `client_name` in `keys.py` says it. Berth checks again.
function clientFault(name) {
  if (/\s/.test(name)) return "cannot contain spaces. Use '-', '_' or '.' instead, as in 'my-app'";
  if (/[^A-Za-z0-9._-]/.test(name)) return "can have only the letters A to Z, digits, '-', '_' and '.'";
  if (name.length > 40) return "can have at most 40 characters";
  if (name === "unnamed") return "cannot be 'unnamed': Berth uses it for keys without a name";
  return null; // also for an empty one, which means no name
}

// `client` is given for an inference key, which has a name. `generates` is given where Berth can make
// the key: "at once", or "when asked". A generated key can be read, one that is typed cannot.
function keyForm({ context, id, client, optional, generates, yes, cancel, send }) {
  const trouble = h("div");
  const key = h("input", {
    id,
    type: "password",
    class: generates && "path",
    autocomplete: "off", // it is no password of the user's
    spellcheck: "false",
    required: !optional,
    "aria-describedby": generates ? `${id}-hint ${id}-generated` : `${id}-hint`,
    oninput: () => {
      if (!visit.drafts.delete(id)) return;
      note.textContent = "";
      drawKey();
    },
    onfocus: () => visit.drafts.has(id) && key.select(), // so that typing or pasting replaces all of it
  });
  const name =
    client !== undefined &&
    h("input", {
      id: `${id}-client`,
      type: "text",
      autocomplete: "off",
      autocapitalize: "off",
      spellcheck: "false",
      value: visit.drafts.get(id)?.client ?? client,
      oninput: () => {
        keepName();
        showFault(null);
      },
      "aria-describedby": `${id}-client-fault ${id}-client-hint`,
    });
  const fault = h("p", { id: `${id}-client-fault`, class: "hint reason", role: "alert" });
  const showFault = (reason) => {
    fault.textContent = reason ? `The client name ${reason}.` : "";
    fault.hidden = !reason;
    name.setAttribute("aria-invalid", String(Boolean(reason)));
  };
  if (name) showFault(null);

  // Read out when it changes.
  const note = h("p", { id: `${id}-generated`, class: "hint", role: "status" });
  const copy = h("button", { type: "button", "aria-label": "Copy the generated key", onclick: () => copyKey(context, key) }, "Copy");
  const drawKey = () => {
    const made = visit.drafts.get(id)?.key;
    key.type = made ? "text" : "password";
    if (made) key.value = made;
    copy.hidden = !made;
  };
  // Only one that was changed: else a new name that somebody else gave meanwhile would be undone.
  const keepName = () => {
    const draft = visit.drafts.get(id);
    if (draft && name) draft.client = name.value === client ? undefined : name.value;
  };
  const generate = (told) => {
    visit.drafts.set(id, { key: newKey() });
    keepName();
    drawKey();
    note.textContent = told;
  };
  if (visit.drafts.has(id)) note.textContent = ONCE;
  else if (generates === "at once") generate(ONCE);
  drawKey();
  if (generates) {
    forgetting.push(() => {
      if (key.type !== "text") return; // it was typed, so it stays
      key.value = "";
      note.textContent = GONE;
      if (generates === "at once") generate(`${GONE} This is a new one. ${ONCE}`);
      drawKey();
    });
  }

  let sending = false;
  const onsubmit = async (event) => {
    event.preventDefault();
    if (sending) return;
    show(trouble);
    const wrong = name && clientFault(name.value.trim());
    if (wrong) {
      showFault(wrong);
      name.focus();
      return;
    }
    sending = true;
    const body = {};
    if (key.value.trim()) body.key = key.value.trim();
    if (name) body.client = name.value.trim() || null;
    try {
      await send(body);
    } catch (error) {
      const panel = problem(error);
      show(trouble, panel);
      panel.focus();
    } finally {
      sending = false;
    }
  };
  const again = h("button", { type: "button", "aria-label": "Generate a key", onclick: () => generate(ONCE) }, "Generate");
  return h(
    "form",
    { onsubmit },
    h(
      "div",
      { class: "fields" },
      name && field(`${id}-client`, "Client", [name, fault], "Who gets the key, for the log and the usage totals. Letters, digits, - _ and . only, no spaces."),
      field(
        id,
        optional ? "New key" : "Key",
        generates ? h("div", { class: "with-button" }, key, copy, again) : key,
        optional ?? (generates ? "Use a generated key, or type one of your own: one long random run of letters, digits and signs without a space." : "One run of letters, digits and signs without a space. Use a long random one."),
      ),
    ),
    generates && note,
    trouble,
    h(
      "p",
      { class: "actions" },
      h("button", { type: "submit", class: "main" }, yes),
      cancel && h("button", { type: "button", onclick: () => {
        visit.drafts.delete(id);
        cancel();
      } }, "Cancel"),
    ),
  );
}

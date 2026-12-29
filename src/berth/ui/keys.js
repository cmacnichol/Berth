// The Keys page: who may ask Berth, and the keys that Berth sends. Berth never gives a key back, so the
// page shows only that there is one, and since when.

import { call } from "./api.js";
import { ask, h, list, show } from "./dom.js";
import { field, problem } from "./entries.js";
import { dated } from "./words.js";

const nameOf = (one) => one.client ?? "Unnamed";
const since = (key) => `Set ${dated(key.set_at)}.`;

export function keysPage(context) {
  const { keys } = context.store;

  // The page shows what has changed meanwhile. What was typed is gone: it may not fit that any more.
  const send = async (method, path, body, message) => {
    try {
      context.keysSaved(await call(method, `keys/${path}`, { query: { version: keys.version }, body }), message);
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
    const buttons = () =>
      h(
        "p",
        { class: "actions" },
        h("button", { type: "button", id: `${id}-change`, "aria-label": `${change} ${title}`, onclick: () => {
          show(place, form(() => {
            show(place, buttons());
            document.getElementById(`${id}-change`).focus();
          }));
          place.querySelector("input").focus();
        } }, change),
        removal,
      );
    show(place, buttons());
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
          id,
          client: one.client ?? "",
          optional: "Leave it empty to change only the name. A new key replaces the old one at once.",
          yes: "Save",
          cancel,
          send: (body) => send("PUT", path, body, "Saved the inference key."),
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

  const sent = ({ id, path, what, key, question }) => {
    const save = (cancel) =>
      keyForm({ id, yes: "Save", cancel, send: (body) => send("PUT", path, body, `Saved the ${what}.`) });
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

  return [
    h("h1", { tabindex: "-1" }, "Keys"),
    keys.problems.length > 0 && h("div", { class: "notice bad" }, list(keys.problems)),
    h(
      "p",
      null,
      "A change counts at once. Berth never shows a key again, and no export has one. The admin key is not here: it stays in its file on the inference host.",
    ),
    h("h2", null, "Inference keys"),
    h("p", null, "Each lets a client use the models. Give every client a key of its own, so that one can be taken back alone."),
    keys.inference.length ? keys.inference.map(inference) : h("p", null, "There is none, so no client can use Berth."),
    h(
      "section",
      { class: "key", "aria-label": "Add an inference key" },
      h("h3", null, "Add an inference key"),
      keyForm({
        id: "key-new",
        client: "",
        yes: "Add key",
        send: (body) => send("POST", "inference", body, "Added the inference key."),
      }),
    ),
    h("h2", null, "Catalog"),
    h("p", null, "The token that Berth and the catalog show each other. The catalog's agent needs the same one."),
    sent({
      id: "key-catalog",
      path: "catalog",
      what: "catalog's token",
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

// `client` is given for an inference key, which has a name.
function keyForm({ id, client, optional, yes, cancel, send }) {
  const trouble = h("div");
  const key = h("input", {
    id,
    type: "password",
    autocomplete: "off", // it is no password of the user's
    spellcheck: "false",
    required: !optional,
    "aria-describedby": `${id}-hint`,
  });
  const name =
    client !== undefined &&
    h("input", {
      id: `${id}-client`,
      type: "text",
      maxlength: 40,
      autocomplete: "off",
      autocapitalize: "off",
      spellcheck: "false",
      value: client,
      "aria-describedby": `${id}-client-hint`,
    });
  const onsubmit = async (event) => {
    event.preventDefault();
    show(trouble);
    const body = {};
    if (key.value.trim()) body.key = key.value.trim();
    if (name) body.client = name.value.trim() || null;
    try {
      await send(body);
    } catch (error) {
      const panel = problem(error);
      show(trouble, panel);
      panel.focus();
    }
  };
  return h(
    "form",
    { onsubmit },
    h(
      "div",
      { class: "fields" },
      name && field(`${id}-client`, "Client", name, "Who gets the key, for the log and the usage totals. Letters, digits, - _ and . only."),
      field(id, optional ? "New key" : "Key", key, optional ?? "One run of letters, digits and signs without a space. Use a long random one."),
    ),
    trouble,
    h(
      "p",
      { class: "actions" },
      h("button", { type: "submit", class: "main" }, yes),
      cancel && h("button", { type: "button", onclick: cancel }, "Cancel"),
    ),
  );
}

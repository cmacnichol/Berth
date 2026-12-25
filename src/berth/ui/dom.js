// Builds elements. Text always goes in as text, never as HTML.

export function h(tag, properties, ...children) {
  const element = document.createElement(tag);
  const { value, ...others } = properties ?? {};
  for (const [name, setting] of Object.entries(others)) {
    if (setting === undefined || setting === null || setting === false) continue;
    if (name.startsWith("on")) element.addEventListener(name.slice(2), setting);
    else element.setAttribute(name, setting === true ? "" : setting);
  }
  element.append(...children.flat(Infinity).filter((child) => child != null && child !== false));
  if (value !== undefined && value !== null) element.value = value; // after a select has its options
  return element;
}

// Puts new content in place. The focus stays on the element with the same id, or goes to what its
// `data-next` names, or to the heading, so that a page that refreshes itself can be used with the
// keyboard.
export function show(container, ...children) {
  const focused = container.contains(document.activeElement) ? document.activeElement : null;
  container.replaceChildren(
    ...children.flat(Infinity).filter((child) => child != null && child !== false),
  );
  if (focused) focusAgain(focused, container);
}

function focusAgain({ id, dataset }, container) {
  const ids = [id, dataset.next].filter(Boolean);
  const next = ids.map((one) => document.getElementById(one)).find(Boolean);
  (next ?? container.querySelector("h1"))?.focus({ preventScroll: true });
}

// As `show`, but leaves everything alone when the new content would look the same. A page that
// refreshes itself is then not read out again, and a text selected on it stays selected. When only
// words differ, such as a time that goes on, they change in place: the focus does not move at all.
export function refreshed(container, ...children) {
  const drawn = [...h("div", null, children).childNodes];
  const now = container.childNodes;
  if (drawn.length === now.length && drawn.every((node, i) => node.isEqualNode(now[i]))) return;
  if (sameElements(now, drawn)) return copyWords(now, drawn);
  show(container, drawn);
}

// Whether both have the same elements with the same attributes. The old buttons then stay, so what a
// button does may depend on nothing but its `id`.
function sameElements(some, others) {
  return (
    some.length === others.length &&
    [...some].every((one, i) =>
      one.nodeType === Node.TEXT_NODE
        ? others[i].nodeType === Node.TEXT_NODE
        : one.cloneNode(false).isEqualNode(others[i].cloneNode(false)) &&
          sameElements(one.childNodes, others[i].childNodes),
    )
  );
}

function copyWords(to, from) {
  [...to].forEach((one, i) => {
    if (one.nodeType !== Node.TEXT_NODE) copyWords(one.childNodes, from[i].childNodes);
    else if (one.data !== from[i].data) one.data = from[i].data;
  });
}

// As `show`, for the fields of a form. A list that has the focus stays, if it would come back the
// same: a new one has forgotten what was typed so far to find an option, and takes the next letter
// for another one.
export function showFields(container, ...children) {
  const fields = children.flat(Infinity).filter((child) => child != null && child !== false);
  const focused = document.activeElement;
  const kept =
    focused?.tagName === "SELECT" && [...container.children].find((child) => child.contains(focused));
  const at = kept ? fields.findIndex((field) => field.isEqualNode(kept)) : -1;
  if (at < 0) return show(container, fields);
  for (const child of [...container.childNodes]) if (child !== kept) child.remove();
  kept.before(...fields.slice(0, at));
  kept.after(...fields.slice(at + 1));
}

export function list(items) {
  return h("ul", null, items.map((item) => h("li", null, item)));
}

// A question in front of the page. Resolves to whether the answer was yes; Escape means no.
export function ask({ title, body, yes, no = "Cancel", danger = false }) {
  return new Promise((resolve) => {
    const dialog = h(
      "dialog",
      { "aria-labelledby": "question", onclose: () => finish(dialog.returnValue === "yes") },
      h("h2", { id: "question" }, title),
      body,
      h(
        "p",
        { class: "actions" },
        h("button", { type: "button", autofocus: true, onclick: () => dialog.close("no") }, no),
        h(
          "button",
          { type: "button", class: danger ? "danger" : "main", onclick: () => dialog.close("yes") },
          yes,
        ),
      ),
    );
    const before = document.activeElement;
    const finish = (answer) => {
      dialog.remove();
      // The page behind the question may have been drawn again meanwhile.
      if (before?.isConnected) before.focus?.();
      else if (before) focusAgain(before, document);
      resolve(answer);
    };
    document.body.append(dialog);
    dialog.showModal();
  });
}

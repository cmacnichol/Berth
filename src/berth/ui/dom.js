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
  if (!focused) return;
  const next = document.getElementById(focused.id) ?? document.getElementById(focused.dataset.next);
  (next ?? container.querySelector("h1"))?.focus({ preventScroll: true });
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
      before?.focus?.();
      resolve(answer);
    };
    document.body.append(dialog);
    dialog.showModal();
  });
}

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
  if (focused) focusAgain(container, focused);
}

function focusAgain(container, focused) {
  const ids = [focused.id, focused.dataset.next].filter(Boolean);
  const next = ids.map((id) => document.getElementById(id)).find(Boolean);
  (next ?? container.querySelector("h1"))?.focus({ preventScroll: true });
}

// As `show`, but leaves alone each child that would look the same. A page that refreshes itself is
// then not read out again, and a text selected on it stays selected. An element with `data-keep`
// stays in any case, and the same is done with its children: a field in it keeps what was typed and
// the cursor, and a screen reader is told of a new text in it. Its own attributes never change.
export function refreshed(container, ...children) {
  const focused = container.contains(document.activeElement) ? document.activeElement : null;
  const drawn = [...h("div", null, children).childNodes];
  const now = [...container.childNodes];
  drawn.forEach((node, i) => {
    if (!now[i]) container.append(node);
    else if (node.isEqualNode(now[i])) return;
    else if (node.dataset?.keep !== undefined && node.id === now[i].id) refreshed(now[i], ...node.childNodes);
    else now[i].replaceWith(node);
  });
  for (const extra of now.slice(drawn.length)) extra.remove();
  if (focused && !focused.isConnected) focusAgain(container, focused);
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

// Puts a text on the clipboard, and resolves to whether it is there. Browsers give a page
// `navigator.clipboard` only over HTTPS or on the same computer, and can refuse it there too. The
// older way works without, in a click. It copies what is selected, so `shownIn` is selected for it.
export async function copied(text, shownIn) {
  try {
    if (navigator.clipboard) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // The older way is left.
  }
  let done = false;
  const put = (event) => {
    event.clipboardData.setData("text/plain", text); // and not the link that is selected
    event.preventDefault();
    done = true;
  };
  getSelection().selectAllChildren(shownIn);
  document.addEventListener("copy", put);
  document.execCommand("copy");
  document.removeEventListener("copy", put);
  getSelection().removeAllRanges();
  return done;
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

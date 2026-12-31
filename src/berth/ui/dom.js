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

// As `show`, but leaves alone each child that would look the same. A page that refreshes itself is
// then not read out again, and a text selected on it stays selected. When only words differ in a
// child, such as a time that goes on, they change in place, and the focus does not move at all.
// An element with `data-keep` stays in any case, and the same is done with its children: a field in
// it keeps what was typed and the cursor, and a screen reader is told of a new text in it. Its own
// attributes never change.
export function refreshed(container, ...children) {
  const focused = container.contains(document.activeElement) ? document.activeElement : null;
  const drawn = [...h("div", null, children).childNodes];
  const now = [...container.childNodes];
  drawn.forEach((node, i) => {
    const old = now[i];
    if (!old) container.append(node);
    else if (node.isEqualNode(old)) return;
    else if (node.dataset?.keep !== undefined && node.id === old.id) refreshed(old, ...node.childNodes);
    else if (sameElements([old], [node])) copyWords([old], [node]);
    else old.replaceWith(node);
  });
  for (const extra of now.slice(drawn.length)) extra.remove();
  if (focused && !focused.isConnected) focusAgain(focused, container);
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

// A table that becomes a block for each row where the columns do not fit. The first cell of a row
// names it. The roles are there because the narrow layout is made of blocks, and a browser then no
// longer takes the elements for a table. Its style shows `data-label` in place of the header.
export function records(columns, rows) {
  return h(
    "table",
    { class: "records", role: "table" },
    h(
      "thead",
      { role: "rowgroup" },
      h("tr", { role: "row" }, columns.map((text) => h("th", { scope: "col", role: "columnheader" }, text))),
    ),
    h(
      "tbody",
      { role: "rowgroup" },
      rows.map(([name, ...cells]) =>
        h(
          "tr",
          { role: "row" },
          h("th", { scope: "row", role: "rowheader" }, name),
          cells.map((cell, i) => h("td", { role: "cell", "data-label": columns[i + 1] }, cell)),
        ),
      ),
    ),
  );
}

// Puts a text on the clipboard, and resolves to whether it is there. Browsers give a page
// `navigator.clipboard` only over HTTPS or on the same computer, and can refuse it there too. The
// older way works without, in a click. It copies what is selected, so `shownIn` is selected for it:
// an element with the text in it, or a field with the text as its value.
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
  const before = document.activeElement;
  if (shownIn.select) {
    shownIn.focus(); // not every browser does that by itself
    shownIn.select();
  } else {
    getSelection().selectAllChildren(shownIn);
  }
  document.addEventListener("copy", put);
  document.execCommand("copy");
  document.removeEventListener("copy", put);
  getSelection().removeAllRanges();
  if (shownIn.select) before?.focus();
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
      // The page behind the question may have been drawn again meanwhile.
      if (before?.isConnected) before.focus?.();
      else if (before) focusAgain(before, document);
      resolve(answer);
    };
    document.body.append(dialog);
    dialog.showModal();
  });
}

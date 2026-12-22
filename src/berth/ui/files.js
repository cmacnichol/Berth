// Choosing a model file from the model folders, one folder at a time.

import { call } from "./api.js";
import { h, show } from "./dom.js";
import { count, size } from "./words.js";

const SHARD = /-(\d{5})-of-(\d{5})\.gguf$/i;

// Resolves to a path, or null when nothing was chosen. `folders` asks for an MLX model's folder.
export function chooseFile({ folders }) {
  return new Promise((resolve) => {
    const place = h("p", { class: "path", role: "status" });
    const contents = h("div", { class: "contents" });
    let chosen = null;
    const dialog = h(
      "dialog",
      { class: "chooser", "aria-labelledby": "chooser-title", onclose: () => finish() },
      h("h2", { id: "chooser-title" }, folders ? "Choose a model folder" : "Choose a file"),
      place,
      contents,
      h(
        "p",
        { class: "actions" },
        h("button", { type: "button", onclick: () => dialog.close() }, "Cancel"),
      ),
    );
    const before = document.activeElement;
    const finish = () => {
      dialog.remove();
      before?.focus?.();
      resolve(chosen);
    };
    const choose = (path) => {
      chosen = path;
      dialog.close();
    };

    async function open(trail) {
      const folder = trail.at(-1);
      let found;
      try {
        found = (await call("GET", "files", { query: folder ? { folder } : {} })).contents;
      } catch (error) {
        show(contents, h("p", { class: "notice bad" }, error.message), up(trail));
        return;
      }
      if (!folder && found.length === 1) return open([found[0].path]); // nothing to choose yet
      place.textContent = folder ?? "Model folders";
      const isModel = found.some((one) => one.name === "config.json");
      const usable = found.filter((one) => one.kind !== "file" || (!folders && isGguf(one)));
      const others = found.length - usable.length;
      show(
        contents,
        up(trail),
        folders &&
          isModel &&
          h(
            "p",
            null,
            h("button", { type: "button", class: "main", onclick: () => choose(folder) }, "Use this folder"),
          ),
        h("ul", null, usable.map((one) => row(one, trail))),
        others > 0 && h("p", { class: "hint" }, `${count(others, "other file")} not shown.`),
        !found.length && h("p", { class: "empty" }, "This folder is empty."),
      );
      contents.querySelector("button")?.focus();
    }

    const up = (trail) =>
      trail.length > 1 &&
      h(
        "p",
        null,
        h("button", { type: "button", onclick: () => open(trail.slice(0, -1)) }, "Up one folder"),
      );

    function row(one, trail) {
      const part = SHARD.exec(one.name);
      if (one.kind === "link") {
        return h("li", { class: "off" }, `${one.name}: a link that leads out of the model folders`);
      }
      if (part && Number(part[1]) !== 1) {
        return h("li", { class: "off" }, `${one.name}: choose part 1 of this split model`);
      }
      const isFolder = one.kind === "folder";
      const act = () => (isFolder ? open([...trail, one.path]) : choose(one.path));
      return h(
        "li",
        null,
        h(
          "button",
          { type: "button", class: isFolder ? "folder" : "file", onclick: act },
          h("span", null, one.name),
          h("span", { class: "hint" }, isFolder ? "folder" : size(one.size_bytes)),
        ),
      );
    }

    document.body.append(dialog);
    dialog.showModal();
    open([]);
  });
}

const isGguf = (one) => one.name.toLowerCase().endsWith(".gguf");

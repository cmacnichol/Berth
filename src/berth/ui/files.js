// Choosing a model file from the model folders, one folder at a time.

import { call } from "./api.js";
import { h, show } from "./dom.js";
import { count, size } from "./words.js";

const SHARD = /-(\d{5})-of-(\d{5})\.gguf$/i;

// Resolves to a path, or null when nothing was chosen. `folders` asks for an MLX model's folder.
// `either`: a gguf file, or a folder with a model in it.
export function chooseFile({ folders, either = false }) {
  return new Promise((resolve) => {
    const place = h("p", { class: "path", role: "status" });
    const contents = h("div", { class: "contents" });
    const cancel = h("button", { type: "button", onclick: () => dialog.close() }, "Cancel");
    let chosen = null;
    let several = false; // whether there is more than one model folder
    const dialog = h(
      "dialog",
      { class: "chooser", "aria-labelledby": "chooser-title", onclose: () => finish() },
      h("h2", { id: "chooser-title" }, folders ? "Choose a model folder" : "Choose a file"),
      place,
      contents,
      h("p", { class: "actions" }, cancel),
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

    // `trail` is the way to the folder from its model folder. Empty, it is the list of those.
    async function open(trail) {
      const folder = trail.at(-1);
      let found;
      try {
        found = (await call("GET", "files", { query: folder ? { folder } : {} })).contents;
      } catch (error) {
        place.textContent = folder ?? "Model folders";
        show(contents, h("p", { class: "notice bad", role: "alert" }, error.message), up(trail));
        (contents.querySelector("button") ?? cancel).focus();
        return;
      }
      if (!folder) {
        several = found.length > 1;
        if (found.length === 1) return open([found[0].path]); // nothing to choose yet
      }
      place.textContent = folder ?? "Model folders";
      const has = (name) => found.some((one) => one.name === name);
      // Some image models have no config.json. Berth looks closer when the model is saved.
      const isModel = has("config.json") || (has("transformer") && has("vae"));
      const usable = found.filter((one) => one.kind !== "file" || (!folders && isGguf(one)));
      const others = found.length - usable.length;
      show(
        contents,
        up(trail),
        (folders || either) &&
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
      (contents.querySelector("button") ?? cancel).focus();
    }

    const up = (trail) =>
      trail.length > (several ? 0 : 1) &&
      h(
        "p",
        null,
        h(
          "button",
          { type: "button", onclick: () => open(trail.slice(0, -1)) },
          trail.length > 1 ? "Up one folder" : "All model folders",
        ),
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
          h("span", null, trail.length ? one.name : one.path), // model folders can share a name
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

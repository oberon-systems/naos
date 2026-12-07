(() => {
  "use strict";

  // The tools a server lists, asked once per page through the web; a runner answers them.
  const asked = new Map();

  function toolsOf(server) {
    if (!server) {
      return Promise.resolve({ tools: [], note: "pick a server first" });
    }
    if (!asked.has(server)) {
      asked.set(
        server,
        fetch(`/mcp/${encodeURIComponent(server)}/tools`, { headers: { Accept: "application/json" } })
          .then((response) => response.json())
          .catch(() => ({ tools: [], note: "the tools could not be asked for" })),
      );
    }
    return asked.get(server);
  }

  // A trailing * names every tool that starts with what precedes it, as the rules do.
  function matching(tools, typed) {
    const stem = typed.endsWith("*") ? typed.slice(0, -1) : typed;
    return tools.filter((tool) => tool.name.startsWith(stem));
  }

  function row(name, description, chosen) {
    const item = document.createElement("button");
    item.type = "button";
    item.className = "tools__item";
    item.dataset.toolsPick = name;
    item.setAttribute("aria-selected", String(chosen));
    const title = document.createElement("span");
    title.className = "tools__name";
    title.textContent = name;
    const note = document.createElement("span");
    note.className = "tools__note";
    note.textContent = description;
    item.append(title, note);
    return item;
  }

  function close() {
    document.querySelectorAll("[data-tools-menu]").forEach((menu) => menu.remove());
  }

  function menuOf(box) {
    let menu = box.querySelector("[data-tools-menu]");
    if (!menu) {
      close();
      menu = document.createElement("div");
      menu.className = "tools";
      menu.dataset.toolsMenu = "";
      menu.setAttribute("role", "listbox");
      box.style.position = "relative";
      box.append(menu);
    }
    return menu;
  }

  async function open(input) {
    const box = input.closest(".field__box") || input;
    const select = input.form && input.form.elements.namedItem(input.dataset.toolsOf);
    const server = select ? select.value : "";
    // a runner may take seconds to list them, so the menu says so at once
    if (server && !asked.has(server)) {
      const waiting = menuOf(box);
      waiting.replaceChildren(Object.assign(document.createElement("p"), {
        className: "tools__footer",
        textContent: `asking a runner for the tools of ${server}\u2026`,
      }));
    }
    const listed = await toolsOf(server);
    if (document.activeElement !== input) {
      return;
    }
    const typed = input.value.trim();
    const found = matching(listed.tools || [], typed);
    const menu = menuOf(box);
    menu.replaceChildren();
    const stem = typed.endsWith("*") ? typed.slice(0, -1) : typed;
    if (stem && found.length > 1) {
      menu.append(row(`${stem}*`, `every tool that starts with ${stem} · ${found.length} now`, true));
    }
    found.slice(0, 50).forEach((tool, at) => {
      menu.append(row(tool.name, tool.description || "", at === 0 && !(stem && found.length > 1)));
    });
    const footer = document.createElement("p");
    footer.className = "tools__footer";
    footer.textContent = listed.note || "";
    menu.append(footer);
  }

  document.addEventListener("focusin", (event) => {
    const input = event.target.closest("[data-tools-of]");
    if (input) {
      open(input);
    }
  });

  document.addEventListener("input", (event) => {
    const input = event.target.closest("[data-tools-of]");
    if (input) {
      open(input);
    }
  });

  // mousedown keeps the focus on the input until the pick is written into it
  document.addEventListener("mousedown", (event) => {
    const pick = event.target.closest("[data-tools-pick]");
    if (pick) {
      event.preventDefault();
      const input = pick.closest(".field__box").querySelector("[data-tools-of]");
      input.value = pick.dataset.toolsPick;
      close();
    } else if (!event.target.closest("[data-tools-of]")) {
      close();
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && document.querySelector("[data-tools-menu]")) {
      close();
    }
  });

  // --- the rules as JSON: CodeMirror when it is there, else the plain textarea it replaces ---

  const KEYS = ["server", "tool", "resource", "effect", "arguments", "max_calls_per_minute", "max_calls"];
  const EFFECTS = ["allow", "deny"];

  // The server of the rule the cursor is in: the "server" of the object around it.
  function serverAround(text, at) {
    const start = text.lastIndexOf("{", at);
    const end = text.indexOf("}", at);
    const rule = text.slice(start < 0 ? 0 : start, end < 0 ? text.length : end);
    const found = /"server"\s*:\s*"([^"]*)"/.exec(rule);
    return found ? found[1] : "";
  }

  function completions(servers) {
    return async (context) => {
      const line = context.state.doc.lineAt(context.pos);
      const before = line.text.slice(0, context.pos - line.from);
      const value = /"(server|tool|effect|resource)"\s*:\s*"([^"]*)$/.exec(before);
      if (value) {
        const from = context.pos - value[2].length;
        let options = [];
        if (value[1] === "server") {
          options = servers.map((name) => ({ label: name, type: "constant" }));
        } else if (value[1] === "effect") {
          options = EFFECTS.map((name) => ({ label: name, type: "keyword" }));
        } else if (value[1] === "tool") {
          const text = context.state.doc.toString();
          const listed = await toolsOf(serverAround(text, context.pos));
          const found = matching(listed.tools || [], value[2]);
          options = found.map((tool) => ({ label: tool.name, detail: tool.description, type: "function" }));
          if (value[2] && found.length > 1) {
            options.unshift({ label: `${value[2]}*`, detail: `every tool that starts with ${value[2]}`, boost: 99 });
          }
          options.push({ label: "*", detail: "every tool of the server" });
        }
        return { from, options, validFor: /^[\w.*-]*$/ };
      }
      const key = /(^|[{,])\s*"(\w*)$/.exec(before);
      if (key) {
        return { from: context.pos - key[2].length, options: KEYS.map((name) => ({ label: name, type: "property" })) };
      }
      return null;
    };
  }

  function enhance(textarea) {
    const CM = window.CodeMirror;
    if (!CM || textarea.dataset.enhanced) {
      return;
    }
    textarea.dataset.enhanced = "true";
    const servers = (textarea.dataset.servers || "").split(",").filter(Boolean);
    const view = new CM.EditorView({
      doc: textarea.value,
      extensions: [
        CM.basicSetup,
        CM.json(),
        CM.linter(CM.jsonParseLinter()),
        CM.lintGutter(),
        CM.autocompletion({ override: [completions(servers)] }),
        CM.EditorView.updateListener.of((update) => {
          if (update.docChanged) {
            textarea.value = update.state.doc.toString();
          }
        }),
      ],
    });
    textarea.hidden = true;
    // CodeMirror rewrites the classes of its own element, so the frame is a box of ours
    const frame = document.createElement("div");
    frame.className = "mcp__editor";
    frame.append(view.dom);
    textarea.after(frame);
  }

  function enhanceAll(root) {
    root.querySelectorAll("[data-rules-json]").forEach(enhance);
  }

  document.addEventListener("DOMContentLoaded", () => enhanceAll(document));
  document.addEventListener("htmx:afterSwap", (event) => enhanceAll(event.target));
})();

(() => {
  "use strict";

  // the keys the runner plays as keys; any other printable key is typed as text
  const KEYS = new Set([
    "Enter", "Backspace", "Tab", "Escape", "Delete", "ArrowLeft", "ArrowUp",
    "ArrowRight", "ArrowDown", "Home", "End", "PageUp", "PageDown",
  ]);
  const BUTTONS = ["left", "middle", "right"];
  const MOVE_MS = 40;
  const MAX_TEXT = 4096;
  const NOTES = {
    off: "the browser VM boots on the agent's first browser call and is gone when the Run ends",
    agent: "a live view only \u2014 frames are never stored, and what you type never reaches the agent",
    mine: "the agent's browser calls are refused until you hand it back \u2014 leaving this tab hands it back",
  };

  function start(element) {
    if (element.dataset.started) {
      return;
    }
    element.dataset.started = "true";
    const find = (name) => element.querySelector(`[data-browser-${name}]`);
    const chip = find("state");
    const label = find("label");
    const take = find("take");
    const release = find("release");
    const view = find("view");
    const frame = find("frame");
    const empty = find("empty");
    const size = find("size");
    const keys = find("keys");
    const note = find("note");
    let viewport = { width: 1280, height: 800 };
    let mine = false;
    let shown = null;
    let moved = 0;

    const scheme = location.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(`${scheme}//${location.host}${element.dataset.browser}`);
    socket.binaryType = "blob";
    const send = (message) => {
      if (socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify(message));
      }
    };
    const input = (event) => mine && send({ input: event });

    function state(reply) {
      mine = reply.held && reply.mine;
      let tone = "off";
      let text = "not started";
      if (reply.held) {
        tone = "held";
        text = mine ? "you hold the browser" : `held by ${reply.user || "another operator"}`;
      } else if (reply.attached) {
        tone = "agent";
        text = "agent drives";
      }
      chip.className = `browser__state browser__state--${tone}`;
      label.textContent = text;
      take.hidden = mine;
      take.disabled = !reply.attached || reply.held;
      release.hidden = !mine;
      view.classList.toggle("browser__view--held", mine);
      keys.textContent = mine ? "keyboard and mouse go to the page" : "read-only";
      note.textContent = mine ? NOTES.mine : reply.attached ? NOTES.agent : NOTES.off;
      if (!reply.attached) {
        frame.hidden = true;
        empty.hidden = false;
      }
      if (mine) {
        view.focus();
      }
    }

    socket.onmessage = (event) => {
      if (typeof event.data !== "string") {
        const url = URL.createObjectURL(event.data);
        const previous = shown;
        shown = url;
        frame.src = url;
        frame.hidden = false;
        empty.hidden = true;
        if (previous) {
          setTimeout(() => URL.revokeObjectURL(previous), 1000);
        }
        return;
      }
      const reply = JSON.parse(event.data);
      if (reply.viewport) {
        viewport = reply.viewport;
        size.textContent = `${viewport.width} \u00d7 ${viewport.height}`;
        view.style.aspectRatio = `${viewport.width} / ${viewport.height}`;
        return;
      }
      state(reply);
    };
    socket.onclose = (event) => {
      mine = false;
      take.disabled = true;
      release.hidden = true;
      take.hidden = false;
      view.classList.remove("browser__view--held");
      keys.textContent = "read-only";
      chip.className = "browser__state browser__state--off";
      label.textContent = event.code === 1000 ? "view ended" : `detached: ${event.reason || event.code}`;
    };

    take.addEventListener("click", () => send({ take: true }));
    release.addEventListener("click", () => send({ release: true }));

    // the frame is drawn at the browser's own aspect, so a point scales straight to it
    function point(event) {
      const box = frame.getBoundingClientRect();
      const x = ((event.clientX - box.left) / box.width) * viewport.width;
      const y = ((event.clientY - box.top) / box.height) * viewport.height;
      return {
        x: Math.max(0, Math.min(viewport.width, Math.round(x))),
        y: Math.max(0, Math.min(viewport.height, Math.round(y))),
      };
    }
    frame.addEventListener("pointerdown", (event) => {
      if (!mine) {
        return;
      }
      event.preventDefault();
      view.focus();
      frame.setPointerCapture(event.pointerId);
      const button = BUTTONS[event.button] || "left";
      input({ type: "mouse", action: "down", button, clicks: Math.min(3, event.detail || 1), ...point(event) });
    });
    frame.addEventListener("pointerup", (event) => {
      const button = BUTTONS[event.button] || "left";
      input({ type: "mouse", action: "up", button, clicks: Math.min(3, event.detail || 1), ...point(event) });
    });
    frame.addEventListener("pointermove", (event) => {
      const now = performance.now();
      if (!mine || now - moved < MOVE_MS) {
        return;
      }
      moved = now;
      input({ type: "mouse", action: "move", button: "none", ...point(event) });
    });
    frame.addEventListener("wheel", (event) => {
      if (!mine) {
        return;
      }
      event.preventDefault();
      input({ type: "wheel", dx: Math.round(event.deltaX), dy: Math.round(event.deltaY), ...point(event) });
    }, { passive: false });
    frame.addEventListener("contextmenu", (event) => mine && event.preventDefault());
    frame.addEventListener("dragstart", (event) => event.preventDefault());

    view.addEventListener("keydown", (event) => {
      if (!mine || event.metaKey || (event.ctrlKey && event.key !== "Enter")) {
        return;
      }
      if (KEYS.has(event.key)) {
        event.preventDefault();
        input({ type: "key", action: "down", key: event.key });
      } else if (event.key.length === 1) {
        event.preventDefault();
        input({ type: "text", text: event.key });
      }
    });
    view.addEventListener("keyup", (event) => {
      if (mine && KEYS.has(event.key)) {
        event.preventDefault();
        input({ type: "key", action: "up", key: event.key });
      }
    });
    view.addEventListener("paste", (event) => {
      const text = event.clipboardData?.getData("text/plain") || "";
      if (mine && text) {
        event.preventDefault();
        input({ type: "text", text: text.slice(0, MAX_TEXT) });
      }
    });

    element.addEventListener("htmx:beforeCleanupElement", () => {
      socket.close();
      if (shown) {
        URL.revokeObjectURL(shown);
      }
    });
  }

  function scan(root) {
    root.querySelectorAll("[data-browser]").forEach(start);
  }

  document.addEventListener("DOMContentLoaded", () => {
    scan(document);
    if (window.htmx) {
      window.htmx.onLoad(scan);
    }
  });
})();

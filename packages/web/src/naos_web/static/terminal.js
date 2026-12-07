(() => {
  "use strict";

  const THEME = { background: "#0b1220", foreground: "#cbd5e1", cursor: "#4ade80" };

  // the guest has one size: a viewer takes it when its operator opens or clicks
  // into it, and otherwise only keeps saying what it wants
  const CLAIM_MS = 5000;
  const FONT = { min: 8, max: 24 };

  function start(element) {
    if (element.dataset.started) {
      return;
    }
    element.dataset.started = "true";
    const font = getComputedStyle(document.body).getPropertyValue("--font-mono");
    const view = element.classList.contains("terminal--window") ? "window" : "panel";
    const fallback = view === "window" ? 13 : 12;
    const stored = `naos.terminal.font.${view}`;
    let design = fallback;
    try {
      const size = Number(localStorage.getItem(stored));
      if (Number.isInteger(size) && size >= FONT.min && size <= FONT.max) {
        design = size;
      }
    } catch (err) {
      console.warn("terminal: the font size is not remembered", err);
    }
    const term = new Terminal({
      scrollback: 10000,
      fontFamily: font,
      fontSize: design,
      theme: THEME,
    });
    // xterm.js answers tmux's device attribute queries through onData, and the answer
    // reached the agent as typed text; tmux does without it
    term.parser.registerCsiHandler({ final: "c" }, () => true);
    term.parser.registerCsiHandler({ prefix: ">", final: "c" }, () => true);
    // Ctrl+V and Ctrl+C over a selection are left to the browser's paste and copy;
    // a bare Ctrl+C still reaches the guest as an interrupt
    term.attachCustomKeyEventHandler((event) => {
      if (!event.ctrlKey || event.altKey || event.metaKey) {
        return true;
      }
      const key = event.key.toLowerCase();
      return !(key === "v" || (key === "c" && term.hasSelection()));
    });
    const fit = new FitAddon.FitAddon();
    term.loadAddon(fit);
    const surface = document.createElement("div");
    surface.className = "terminal__surface";
    element.appendChild(surface);
    term.open(surface);
    // WebGL draws a full redraw fast; without it, or once its context is lost, the DOM renderer draws
    if (window.WebglAddon) {
      try {
        const webgl = new WebglAddon.WebglAddon();
        webgl.onContextLoss(() => webgl.dispose());
        term.loadAddon(webgl);
      } catch (err) {
        console.warn("terminal: no WebGL, drawing with the DOM", err);
      }
    }

    // a background tab paints no frames, so the fit may not wait for one
    let fitting = false;
    let driving = true;
    let socket = null;

    function claim(take = false) {
      if (socket && socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ cols: term.cols, rows: term.rows, view, take }));
      }
    }
    const take = () => claim(true);

    // a viewer that does not hold the size shows the holder's grid instead, and
    // shrinks the font, never past the design size, until that grid fits
    function squeeze() {
      const style = getComputedStyle(surface);
      const viewport = surface.querySelector(".xterm-viewport");
      const bar = viewport ? viewport.offsetWidth - viewport.clientWidth : 0;
      const width = parseFloat(style.width) - bar;
      const height = parseFloat(style.height);
      for (let pass = 0; pass < 2; pass += 1) {
        const cell = term._core._renderService.dimensions.css.cell;
        if (!cell.width || !cell.height) {
          return;
        }
        const scale = Math.min(
          width / (cell.width * term.cols),
          height / (cell.height * term.rows),
        );
        const size = Math.max(6, Math.min(design, Math.floor(term.options.fontSize * scale)));
        if (size === term.options.fontSize) {
          return;
        }
        term.options.fontSize = size;
      }
    }

    const refit = () => {
      if (fitting || element.clientWidth === 0 || element.clientHeight === 0) {
        return;
      }
      fitting = true;
      try {
        if (driving) {
          term.options.fontSize = design;
          fit.fit();
          claim();
        } else {
          squeeze();
        }
      } finally {
        fitting = false;
      }
    };
    refit();
    document.fonts?.ready.then(refit);
    window.addEventListener("resize", refit);

    const scope = element.closest(".run__body, .window") || document;
    const state = scope.querySelector("[data-terminal-state]");
    const keys = scope.querySelector("[data-terminal-keys]");
    const sizes = scope.querySelector("[data-terminal-font]");

    function label() {
      const button = (name) => sizes.querySelector(`[data-font="${name}"]`);
      button("smaller").disabled = design <= FONT.min;
      button("larger").disabled = design >= FONT.max;
      button("reset").disabled = design === fallback;
      button("reset").textContent = String(design);
    }

    if (sizes) {
      // keeps the keyboard in the terminal while its operator clicks a size
      sizes.addEventListener("mousedown", (event) => event.preventDefault());
      sizes.addEventListener("click", (event) => {
        const button = event.target.closest("[data-font]");
        if (!button) {
          return;
        }
        const step = { smaller: -1, larger: 1 }[button.dataset.font];
        design = step ? Math.min(FONT.max, Math.max(FONT.min, design + step)) : fallback;
        try {
          if (design === fallback) {
            localStorage.removeItem(stored);
          } else {
            localStorage.setItem(stored, String(design));
          }
        } catch (err) {
          console.warn("terminal: the font size is not remembered", err);
        }
        label();
        refit();
      });
      label();
    }
    // following is where the reader left the scroll: at the bottom it keeps up,
    // scrolled back it stays put until they scroll down to the end again
    let following = true;
    term.onScroll(() => {
      const buffer = term.buffer.active;
      following = buffer.viewportY >= buffer.baseY;
    });

    const scheme = location.protocol === "https:" ? "wss:" : "ws:";
    socket = new WebSocket(`${scheme}//${location.host}${element.dataset.stream}`);
    socket.binaryType = "arraybuffer";
    socket.onopen = take;
    const keep = setInterval(claim, CLAIM_MS);
    term.textarea?.addEventListener("focus", take);
    // a click on a focused terminal and a return to its window fire no focus of their own
    element.addEventListener("pointerdown", take);
    const refocus = () => document.activeElement === term.textarea && take();
    window.addEventListener("focus", refocus);
    const encoder = new TextEncoder();
    term.onData((typed) => {
      if (driving && socket.readyState === WebSocket.OPEN) {
        socket.send(encoder.encode(typed));
      }
    });
    socket.onmessage = (event) => {
      if (typeof event.data === "string") {
        const reply = JSON.parse(event.data);
        const held = driving;
        driving = reply.driving;
        term.options.disableStdin = !driving;
        if (keys) {
          keys.textContent = driving ? "keyboard" : "read-only";
        }
        if (!driving) {
          if (term.cols !== reply.cols || term.rows !== reply.rows) {
            term.resize(reply.cols, reply.rows);
          }
          squeeze();
        } else if (!held) {
          refit();
        }
        return;
      }
      term.write(new Uint8Array(event.data), () => following && term.scrollToBottom());
    };
    socket.onclose = (event) => {
      if (state) {
        state.textContent = event.code === 1000 ? "stream ended" : `detached: ${event.reason || event.code}`;
      }
    };

    const resize = new ResizeObserver(refit);
    resize.observe(element);
    element.addEventListener("htmx:beforeCleanupElement", () => {
      clearInterval(keep);
      window.removeEventListener("resize", refit);
      window.removeEventListener("focus", refocus);
      resize.disconnect();
      socket.close();
      term.dispose();
    });
  }

  function scan(root) {
    root.querySelectorAll(".terminal[data-stream]").forEach(start);
  }

  document.addEventListener("DOMContentLoaded", () => {
    scan(document);
    if (window.htmx) {
      window.htmx.onLoad(scan);
    }
  });
})();

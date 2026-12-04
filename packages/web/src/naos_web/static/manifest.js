(() => {
  "use strict";

  // The file stays in this browser: its text goes into the form, which posts it to be read.
  document.addEventListener("change", (event) => {
    const input = event.target.closest("[data-manifest-file]");
    if (!input || !input.files.length) return;
    const field = input.closest("[data-manifest-field]");
    const file = input.files[0];
    file.text().then((text) => {
      field.querySelector("[data-manifest-label]").value = file.name;
      const area = field.querySelector("[data-manifest-text]");
      area.value = text;
      area.dispatchEvent(new Event("change", { bubbles: true }));
    });
  });
})();

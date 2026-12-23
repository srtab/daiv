/**
 * Alpine component: whether a configuration section's form has unsaved edits, and the question asked before a link
 * drops them. Closing or reloading the tab, and any other way out, gets the browser's own prompt.
 *
 * Dirty compares the form's values with those the page loaded with, so a picker that fills a hidden input, or a row
 * added, removed or reordered, counts as an edit, and undoing an edit clears it.
 */
(() => {
  // An added row posts fields of its own, and removing it leaves the count raised.
  const isTransient = (name) => name === "csrfmiddlewaretoken" || name.endsWith("-TOTAL_FORMS");

  const leavesPage = (link) =>
    ["http:", "https:"].includes(link.protocol) &&
    (!link.target || link.target === "_self") &&
    !link.hasAttribute("download") &&
    !link.getAttribute("href").startsWith("#");

  document.addEventListener("alpine:init", () => {
    Alpine.data("configPage", ({ dirty = false } = {}) => ({
      dirty,
      destination: "",
      // Lets one unload through: a save, a discard or a confirmed leave.
      _leaving: false,
      _baseline: "",

      init() {
        // A re-rendered rejected save holds edits the server never stored: it stays dirty.
        if (!this.dirty) document.addEventListener("alpine:initialized", () => this._trackEdits(), { once: true });
        this.$watch("dirty", (dirty) => {
          if (dirty) this.$nextTick(() => this._revealFocus());
        });
        document.addEventListener("click", (event) => this._guardLink(event));
        window.addEventListener("submit", (event) => {
          if (!event.defaultPrevented && event.target === this.$refs.form) this._leaving = true;
        });
        window.addEventListener("beforeunload", (event) => {
          if (this.dirty && !this._leaving) event.preventDefault();
          this._leaving = false;
        });
      },

      _trackEdits() {
        this._baseline = this._serialize();
        // After Alpine has applied what the event changed to the inputs it binds.
        const check = () =>
          setTimeout(() => {
            this.dirty = this._serialize() !== this._baseline;
          });
        for (const type of ["input", "change", "click", "keyup"]) this.$refs.form.addEventListener(type, check);
      },

      _serialize() {
        return JSON.stringify([...new FormData(this.$refs.form)].filter(([name]) => !isTransient(name)));
      },

      // The bar can rise over the field being typed in.
      _revealFocus() {
        const { activeElement } = document;
        if (this.$refs.form.contains(activeElement)) activeElement.scrollIntoView({ block: "nearest" });
      },

      _guardLink(event) {
        if (!this.dirty || event.defaultPrevented || event.button !== 0) return;
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        const link = event.target.closest("a[href]");
        if (!link || !leavesPage(link)) return;
        if (link === this.$refs.discard) {
          this._leaving = true;
          return;
        }
        event.preventDefault();
        this.destination = link.href;
        this.$refs.leaveDialog.showModal();
      },

      leave() {
        this._leaving = true;
        window.location.assign(this.destination);
      },

      // `form.submit()` fires no submit event, so nothing else marks this save as leaving.
      clearSecret(name) {
        document.getElementsByName(name)[0].value = "on";
        this._leaving = true;
        this.$refs.form.submit();
      },
    }));
  });
})();

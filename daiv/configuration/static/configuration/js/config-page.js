/**
 * Alpine component: whether a configuration section's form has unsaved edits (`unsaved-edits.js`), and the question
 * asked before a link drops them. Closing or reloading the tab, and any other way out, gets the browser's own prompt.
 */
(() => {
  const leavesPage = (link) =>
    ["http:", "https:"].includes(link.protocol) &&
    (!link.target || link.target === "_self") &&
    !link.hasAttribute("download") &&
    !link.getAttribute("href").startsWith("#");

  document.addEventListener("alpine:init", () => {
    Alpine.data("configPage", ({ dirty = false } = {}) => ({
      ...window.unsavedEdits({ dirty }),
      destination: "",
      // Lets one unload through: a save, a discard or a confirmed leave.
      _leaving: false,

      init() {
        this._trackEdits();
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

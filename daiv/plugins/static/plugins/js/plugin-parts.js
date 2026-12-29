/**
 * The skills and commands on a plugin's page (`plugins/_plugin_parts.html`), each a link to its own page. Coming back
 * shows the row the reader left from: the address of its history entry names it, so the server marks it with `x-ref="at"`.
 */
document.addEventListener("alpine:init", () => {
  Alpine.data("pluginParts", () => ({
    all: false,
    _followed: null,

    init() {
      this._onPageShow = (event) => {
        if (event.persisted && this._followed) this._comeBack();
      };
      window.addEventListener("pageshow", this._onPageShow);
      this.$nextTick(() => this._show(this.$refs.at));
    },

    destroy() {
      window.removeEventListener("pageshow", this._onPageShow);
    },

    follow(event) {
      if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      this._followed = event.currentTarget;
      window.history.replaceState(window.history.state, "", this._followed.dataset.back);
    },

    // The row's model may have changed on the page it led to, so only edits the owner hasn't saved keep this one.
    _comeBack() {
      if (this.dirty || this.heldEdited) this._show(this._followed);
      else window.location.replace(window.location.pathname + window.location.search);
    },

    _show(link) {
      if (!link) return;
      link.focus({ preventScroll: true });
      link.scrollIntoView({ block: "center" });
    },
  }));
});

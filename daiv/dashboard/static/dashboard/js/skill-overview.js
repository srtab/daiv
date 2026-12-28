/**
 * The Overview of a skill's page: copying its command, and its Model fact (`dashboard/_skill_model_fact.html`), saved
 * when the picker's menu closes. The answer is the fact's HTML; a choice that didn't save goes back to the stored one.
 */
document.addEventListener("alpine:init", () => {
  Alpine.data("copyCommand", (command) => ({
    copied: false,

    async copy() {
      this.copied = await Alpine.store("sessionActions").copyText(command);
      if (this.copied) setTimeout(() => (this.copied = false), 2000);
    },
  }));

  Alpine.data("skillModel", (url) => ({
    saving: false,

    async save({ model, thinking_level: level }) {
      const picker = this.$root.querySelector("[data-picker]");
      const stored = JSON.parse(picker.dataset.picker);
      if (this.saving || (model === stored.model && level === stored.thinkingLevel)) return;
      const body = new FormData();
      body.set("csrfmiddlewaretoken", this.$root.querySelector("[name=csrfmiddlewaretoken]").value);
      body.set("model", model);
      body.set("thinking_level", level);
      this.saving = true;
      const answer = await window.fetchHtml(url, { method: "POST", body });
      const fact = answer?.getElementById("skill-model");
      this.saving = false;
      if (!fact) {
        window.Alpine.$data(picker).setSelection(stored.model, stored.thinkingLevel);
        window.showToast(gettext("Couldn’t save. Check your connection and try again."), "error");
        return;
      }
      const hadFocus = [document.body, null].includes(document.activeElement) || this.$root.contains(document.activeElement);
      this.$root.replaceWith(fact);
      if (hadFocus) fact.querySelector("button")?.focus({ preventScroll: true });
      window.showToast(gettext("Model saved."), "success");
    },
  }));
});

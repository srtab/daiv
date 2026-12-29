/**
 * A skill's switch, in its row and on its page (`skills/_switch.html`). It posts the status it names, and the server
 * answers with the HTML of everything that changes, each part with the id of the one it replaces.
 */
document.addEventListener("alpine:init", () => {
  /** Puts each part of `answer` in place of the one on screen. A part that isn't there is on another page of the list. */
  function show(answer) {
    for (const part of answer.querySelectorAll("[data-part]")) {
      const shown = document.getElementById(part.id);
      if (!shown) continue;
      const hadFocus = shown.contains(document.activeElement);
      shown.replaceWith(part);
      if (hadFocus) (part.querySelector('[role="switch"]') ?? part.querySelector("a, button"))?.focus();
    }
  }

  Alpine.data("skillSwitch", (name, asks) => ({
    saving: false,

    press() {
      if (this.saving) return;
      if (asks) this.$refs.confirmDialog.showModal();
      else this.save();
    },

    confirm(event) {
      if (event.submitter?.formMethod === "dialog") return;
      event.preventDefault();
      this.$refs.confirmDialog.close();
      this.save();
    },

    async save() {
      const form = this.$refs.form;
      const isActive = new FormData(form).get("status") === "active";
      this.saving = true;
      const address = form.action + window.location.search;
      const answer = await window.fetchHtml(address, { method: "POST", body: new FormData(form) });
      this.saving = false;
      if (!answer) {
        window.showToast(gettext("Couldn’t save. Check your connection and try again."), "error");
        return;
      }
      show(answer);
      const text = isActive ? gettext("%(name)s is active.") : gettext("%(name)s is disabled.");
      window.showToast(interpolate(text, { name }, true), "success");
    },
  }));
});

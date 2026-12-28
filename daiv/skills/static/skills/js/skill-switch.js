/**
 * A skill's switch, in its row and on its page (`skills/_switch.html`). It posts the status it names, and the server
 * answers with the HTML of everything that changes, each part with the id of the one it replaces.
 */
document.addEventListener("alpine:init", () => {
  /** Puts each part of `html` in place of the one on screen. A part that isn't there is on another page of the list. */
  function show(html) {
    const parts = new DOMParser().parseFromString(html, "text/html").querySelectorAll("[data-part]");
    for (const part of parts) {
      const shown = document.getElementById(part.id);
      if (!shown) continue;
      const hadFocus = shown.contains(document.activeElement);
      shown.replaceWith(part);
      if (hadFocus) (part.querySelector('[role="switch"]') ?? part.querySelector("a, button"))?.focus();
    }
  }

  async function post(form) {
    try {
      const response = await fetch(form.action + window.location.search, { method: "POST", body: new FormData(form) });
      // Whoever is signed out is sent to the sign-in page, which is no answer.
      return response.ok && !response.redirected ? await response.text() : null;
    } catch {
      return null;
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
      const html = await post(form);
      this.saving = false;
      if (html === null) {
        window.showToast(gettext("Couldn’t save. Check your connection and try again."), "error");
        return;
      }
      show(html);
      const text = isActive ? gettext("%(name)s is active.") : gettext("%(name)s is disabled.");
      window.showToast(interpolate(text, { name }, true), "success");
    },
  }));
});

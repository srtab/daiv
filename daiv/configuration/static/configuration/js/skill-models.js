/**
 * The Models tab of a skill's page (`configuration/skill_models.html`): its save bar shows while a picker differs from
 * what is stored, and the browser asks before leaving then, but for **Discard** and the save itself.
 */
document.addEventListener("alpine:init", () => {
  Alpine.data("skillModels", ({ dirty = false } = {}) => ({
    ...window.unsavedEdits({ dirty }),
    leaving: false,

    init() {
      this._trackEdits();
      window.addEventListener("beforeunload", (event) => {
        if (this.dirty && !this.leaving) event.preventDefault();
      });
      window.addEventListener("pageshow", () => (this.leaving = false));
    },
  }));
});

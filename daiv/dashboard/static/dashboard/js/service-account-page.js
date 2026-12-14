/**
 * A service account's page header: the inline name field and the Deactivate / Activate button, each saved on its own
 * with `PATCH api:service_account_update`. While a save runs, its control is disabled; a refused name (422) shows the
 * server's message under the field; any other failure shows the save-error toast and puts the saved value back.
 */
(function () {
  function serviceAccountPage({ url, csrfToken, name, active, labels }) {
    return {
      labels,
      saved: name,
      draft: name,
      active,
      saving: null,
      nameError: "",

      _patch(body) {
        return fetch(url, {
          method: "PATCH",
          headers: {
            "Content-Type": "application/json",
            Accept: "application/json",
            "X-CSRFToken": csrfToken,
          },
          body: JSON.stringify(body),
        });
      },

      get keyPlaceholder() {
        return this.labels.keyPlaceholder.replace("%(name)s", () => this.saved);
      },

      restoreName() {
        this.draft = this.saved;
        this.nameError = "";
      },

      onNameKeydown(event) {
        // Enter or Escape can end an IME composition; Safari sends that Enter with isComposing false.
        if (event.isComposing || event.keyCode === 229) return;
        if (event.key === "Enter") {
          event.preventDefault();
          this.saveName({ fromEnter: true });
        } else if (event.key === "Escape") {
          event.preventDefault();
          this.restoreName();
        }
      },

      // Enter and the blur that may follow both land here; `saving` lets only the first one through.
      async saveName({ fromEnter }) {
        if (this.saving) return;
        const next = this.draft.trim();
        if (!next || next === this.saved) {
          this.restoreName();
          return;
        }
        this.saving = "name";
        let keepFocus = fromEnter;
        try {
          const response = await this._patch({ name: next });
          if (response.status === 422) {
            this.nameError = (await response.json()).detail ?? "";
            if (!fromEnter) this.draft = this.saved;
            return;
          }
          if (!response.ok) throw new Error(`save failed: ${response.status}`);
          this.saved = (await response.json()).name;
          this.restoreName();
          document.title = document.title.replace(/^.*(?= — )/, () => this.saved);
          this.$dispatch("service-account-renamed", { name: this.saved });
        } catch {
          this.restoreName();
          keepFocus = false;
          window.showToast(this.labels.saveError, "error");
        } finally {
          this.saving = null;
          if (keepFocus) this.$nextTick(() => this.$refs.name?.focus());
        }
      },

      async setActive(value) {
        if (this.saving) return;
        this.saving = "active";
        try {
          const response = await this._patch({ is_active: value });
          if (!response.ok) throw new Error(`save failed: ${response.status}`);
          this.active = (await response.json()).is_active;
        } catch {
          window.showToast(this.labels.saveError, "error");
        } finally {
          this.saving = null;
        }
      },
    };
  }

  window.serviceAccountPage = serviceAccountPage;
})();

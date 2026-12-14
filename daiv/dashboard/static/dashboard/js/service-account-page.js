/**
 * A service account's page: the inline name field, Deactivate / Activate and the Repositories list, each saved on its
 * own, its control disabled while the save runs. A refused name (422) shows the server's message under the field; any
 * other failure shows a toast, a refused repository's message or the save error, and puts the saved value back.
 * The picker's rows are `codebase/_repo_picker_options.html`, which call `toggleRepo` and its siblings here.
 */
(function () {
  class SaveRefused extends Error {}

  function serviceAccountPage({
    url,
    csrfToken,
    name,
    active,
    repositories = [],
    repositoryAddUrl = "",
    repositoryRemoveUrl = "",
    labels,
  }) {
    return {
      labels,
      saved: name,
      draft: name,
      active,
      saving: null,
      nameError: "",
      repositories: repositories.map((repo) => ({ ...repo })),
      _savedRepositories: repositories.map((repo) => ({ ...repo })),
      repoSaving: false,
      removing: "",
      pickerOpen: false,
      pickerAnchor: null,
      repoLoading: false,
      _announceOpen: null,

      init() {
        this._announceOpen = window.surfaceGroup.join(() => this.closeRepoPicker());
        this.$el.addEventListener("htmx:beforeRequest", (event) => {
          if (event.target === this.$refs.repoSearch) this.repoLoading = true;
        });
        this.$el.addEventListener("htmx:afterSwap", (event) => {
          if (event.target === this.$refs.repoPickerList) this.repoLoading = false;
        });
        for (const name of ["htmx:sendError", "htmx:responseError"]) {
          this.$el.addEventListener(name, (event) => this._pickerRequestFailed(event.target));
        }
      },

      _request(method, target, body) {
        const headers = { Accept: "application/json", "X-CSRFToken": csrfToken };
        if (body !== undefined) headers["Content-Type"] = "application/json";
        return fetch(target, {
          method,
          headers,
          body: body === undefined ? undefined : JSON.stringify(body),
        });
      },

      _patch(body) {
        return this._request("PATCH", url, body);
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

      get listedSlugs() {
        return this.repositories.map((repo) => repo.repo_id).join(",");
      },

      removeLabel(slug) {
        return this.labels.removeRepository.replace("%(slug)s", () => slug);
      },

      isRepoSelected() {
        return false;
      },

      isRepoPressed() {
        return false;
      },

      canToggleRepo() {
        return !this.repoSaving;
      },

      selectionNote() {
        return "";
      },

      toggleRepo(slug) {
        this.addRepository(slug);
      },

      openRepoPicker(trigger = null) {
        if (this.repoSaving) return;
        this.pickerAnchor = trigger ? this._anchorUnder(trigger) : null;
        this.pickerOpen = true;
        this._announceOpen();
        this.$nextTick(() => {
          const input = this.$refs.repoSearch;
          if (!input) return;
          requestAnimationFrame(() => input.focus({ preventScroll: true }));
          input.value = "";
          this.repoLoading = true;
          window.htmx.trigger(input, "refresh");
        });
      },

      closeRepoPicker() {
        this.pickerOpen = false;
      },

      escapeRepoPicker() {
        if (!this.pickerOpen) return;
        this.closeRepoPicker();
        this._focusAddRepository();
      },

      _focusAddRepository() {
        this.$nextTick(() => {
          const add = this.repositories.length ? this.$refs.addRepository : this.$refs.addFirstRepository;
          add?.focus();
        });
      },

      _anchorUnder(trigger) {
        const box = this.$refs.repositories.getBoundingClientRect();
        const button = trigger.getBoundingClientRect();
        return { top: Math.round(button.bottom - box.top), right: Math.round(box.right - button.right) };
      },

      _pickerRequestFailed(target) {
        if (target === this.$refs.repoSearch) {
          this.repoLoading = false;
          window.pickerError.showIn(this.$refs.repoPickerList);
        } else if (target?.matches?.("[data-picker-sentinel]")) {
          target.replaceWith(window.pickerError.row(target));
        }
      },

      _restoreRepositories(error) {
        this.repositories = this._savedRepositories.map((repo) => ({ ...repo }));
        window.showToast(error instanceof SaveRefused ? error.message : this.labels.saveError, "error");
      },

      async _refusal(response) {
        const { detail } = await response.json().catch(() => ({}));
        return new SaveRefused(typeof detail === "string" && detail ? detail : this.labels.saveError);
      },

      async addRepository(slug) {
        if (this.repoSaving || this.repositories.some((repo) => repo.repo_id === slug)) return;
        this.closeRepoPicker();
        this.repoSaving = true;
        this.repositories = [...this.repositories, { repo_id: slug, reachable: true }];
        try {
          const response = await this._request("POST", repositoryAddUrl, { repo_id: slug });
          if (response.status === 422) throw await this._refusal(response);
          if (!response.ok) throw new Error(`save failed: ${response.status}`);
          const { repo_id, reachable } = await response.json();
          this._savedRepositories = [
            ...this._savedRepositories.filter((repo) => repo.repo_id !== repo_id),
            { repo_id, reachable },
          ];
          this.repositories = this._savedRepositories.map((repo) => ({ ...repo }));
        } catch (error) {
          this._restoreRepositories(error);
        } finally {
          this.repoSaving = false;
          this._focusAddRepository();
        }
      },

      confirmRemove(slug) {
        if (this.repoSaving) return;
        this.removing = slug;
        this.$refs.removeDialog.showModal();
      },

      async removeRepository() {
        const slug = this.removing;
        this.$refs.removeDialog.close();
        if (!slug || this.repoSaving) return;
        this.repoSaving = true;
        try {
          const response = await this._request(
            "DELETE",
            `${repositoryRemoveUrl}?repo_id=${encodeURIComponent(slug)}`,
          );
          if (!response.ok) throw new Error(`save failed: ${response.status}`);
          this._savedRepositories = this._savedRepositories.filter((repo) => repo.repo_id !== slug);
          this.repositories = this._savedRepositories.map((repo) => ({ ...repo }));
        } catch (error) {
          this._restoreRepositories(error);
        } finally {
          this.repoSaving = false;
          this.removing = "";
          this._focusAddRepository();
        }
      },
    };
  }

  window.serviceAccountPage = serviceAccountPage;
})();

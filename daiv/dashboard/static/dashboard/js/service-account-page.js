/**
 * A service account's page: the inline name field, Deactivate / Activate, the Repositories list and each repository's
 * subscribers, and the Model section's default model and thinking level, each saved on its own, its control disabled
 * while the save runs. A refused name or model (422) shows the server's message under the field; any other failure
 * shows a toast, a refused repository's or subscriber's message or the save error, and puts the saved value back. The
 * repository picker's rows are `codebase/_repo_picker_options.html`, which call `toggleRepo` and its siblings here; the
 * subscriber picker's are `accounts/_subscriber_picker_list.html`, which call `addSubscriber`. The model picker
 * (`automation/_agent_picker.html`) dispatches `agent-picker-closed`, which calls `saveModel`.
 */
(function () {
  class SaveRefused extends Error {}

  const LABELS = {
    active: gettext("Active"),
    inactive: gettext("Inactive"),
    cantRun: gettext("Can't run"),
    saveError: gettext("Couldn't save. Check your connection and try again."),
    keyPlaceholder: gettext("Key name (e.g. %(name)s production)"),
    removeRepository: gettext("Remove %(slug)s"),
    addSubscriber: gettext("Add subscriber to %(slug)s"),
    removeSubscriber: gettext("Remove %(name)s from %(slug)s's subscribers"),
    removalNote: gettext("Removing it also unsubscribes %(names)s."),
  };

  const copyRepository = (repo) => ({
    ...repo,
    subscribers: (repo.subscribers ?? []).map((person) => ({ ...person })),
  });

  function serviceAccountPage({
    url,
    csrfToken,
    name,
    active,
    repositories = [],
    repositoryAddUrl = "",
    repositoryRemoveUrl = "",
    subscriberAddUrl = "",
    subscriberRemoveUrl = "",
    modelUrl = "",
    model = "",
    thinkingLevel = "",
    cantRun = false,
  }) {
    return {
      labels: LABELS,
      saved: name,
      draft: name,
      active,
      cantRun,
      savedModel: model,
      savedThinkingLevel: thinkingLevel,
      modelError: "",
      saving: null,
      nameError: "",
      repositories: repositories.map(copyRepository),
      _savedRepositories: repositories.map(copyRepository),
      repoSaving: false,
      removing: "",
      pickerOpen: false,
      pickerAnchor: null,
      repoLoading: false,
      rowSaving: "",
      subscriberPickerOpen: false,
      subscriberAnchor: null,
      subscriberRepo: "",
      subscriberLoading: false,
      _announceOpen: null,

      init() {
        this._announceOpen = window.surfaceGroup.join(() => {
          this.closeRepoPicker();
          this.closeSubscriberPicker();
        });
        this.$el.addEventListener("htmx:beforeRequest", (event) => {
          if (event.target === this.$refs.repoSearch) this.repoLoading = true;
          if (event.target === this.$refs.subscriberSearch) this.subscriberLoading = true;
        });
        this.$el.addEventListener("htmx:afterSwap", (event) => {
          if (event.target === this.$refs.repoPickerList) this.repoLoading = false;
          if (event.target === this.$refs.subscriberPickerList) this.subscriberLoading = false;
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

      // A response that saved; a 422 throws the server's message, for `_toastFailure` to show.
      async _save(method, target, body) {
        const response = await this._request(method, target, body);
        if (response.status === 422) throw await this._refusal(response);
        if (!response.ok) throw new Error(`save failed: ${response.status}`);
        return response;
      },

      async _refusal(response) {
        const { detail } = await response.json().catch(() => ({}));
        return new SaveRefused(typeof detail === "string" && detail ? detail : this.labels.saveError);
      },

      _toastFailure(error) {
        window.showToast(error instanceof SaveRefused ? error.message : this.labels.saveError, "error");
      },

      get keyPlaceholder() {
        return interpolate(this.labels.keyPlaceholder, { name: this.saved }, true);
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

      get status() {
        if (!this.active) return "inactive";
        return this.cantRun ? "cantRun" : "active";
      },

      get modelSet() {
        return Boolean(this.savedModel || this.savedThinkingLevel);
      },

      async saveModel({ model = "", thinking_level = "" } = {}) {
        if (model === this.savedModel && thinking_level === this.savedThinkingLevel) return;
        if (this.saving) {
          this._setModelPicker(this.savedModel, this.savedThinkingLevel);
          return;
        }
        this.saving = "model";
        this.modelError = "";
        try {
          const response = await this._request("PATCH", modelUrl, {
            agent_model: model,
            agent_thinking_level: thinking_level,
          });
          if (response.status === 422) {
            this.modelError = (await response.json()).detail ?? "";
            return;
          }
          if (!response.ok) throw new Error(`save failed: ${response.status}`);
          const saved = await response.json();
          this.savedModel = saved.agent_model;
          this.savedThinkingLevel = saved.agent_thinking_level;
          this.cantRun = false;
        } catch {
          window.showToast(this.labels.saveError, "error");
        } finally {
          this._setModelPicker(this.savedModel, this.savedThinkingLevel);
          this.saving = null;
        }
      },

      useDefaultModel() {
        this._setModelPicker("", "");
        this.saveModel({ model: "", thinking_level: "" });
      },

      _setModelPicker(model, thinkingLevel) {
        const root = this.$refs.modelPicker?.firstElementChild;
        if (root) window.Alpine.$data(root).setSelection(model, thinkingLevel);
      },

      get listedSlugs() {
        return this.repositories.map((repo) => repo.repo_id).join(",");
      },

      removeLabel(slug) {
        return interpolate(this.labels.removeRepository, { slug }, true);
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
        this.closeSubscriberPicker();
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
        } else if (target === this.$refs.subscriberSearch) {
          this.subscriberLoading = false;
          window.pickerError.showIn(this.$refs.subscriberPickerList);
        } else if (target?.matches?.("[data-picker-sentinel]")) {
          target.replaceWith(window.pickerError.row(target));
        }
      },

      _restoreRepositories(error) {
        this.repositories = this._savedRepositories.map(copyRepository);
        this._toastFailure(error);
      },

      async addRepository(slug) {
        if (this.repoSaving || this.repositories.some((repo) => repo.repo_id === slug)) return;
        this.closeRepoPicker();
        this.repoSaving = true;
        this.repositories = [...this.repositories, { repo_id: slug, reachable: true, subscribers: [] }];
        try {
          const response = await this._save("POST", repositoryAddUrl, { repo_id: slug });
          const { repo_id, reachable, subscribers } = await response.json();
          this._savedRepositories = [
            ...this._savedRepositories.filter((repo) => repo.repo_id !== repo_id),
            copyRepository({ repo_id, reachable, subscribers }),
          ];
          this.repositories = this._savedRepositories.map(copyRepository);
        } catch (error) {
          this._restoreRepositories(error);
        } finally {
          this.repoSaving = false;
          this._focusAddRepository();
        }
      },

      confirmRemove(slug) {
        if (this.repoSaving || this.rowSaving === slug) return;
        this.removing = slug;
        this.$refs.removeDialog.showModal();
      },

      get removalNote() {
        const repo = this.repositories.find((row) => row.repo_id === this.removing);
        if (!repo?.subscribers.length) return "";
        const names = repo.subscribers.map((person) => person.name);
        const list = new Intl.ListFormat(document.documentElement?.lang || "en", { type: "conjunction" });
        return interpolate(this.labels.removalNote, { names: list.format(names) }, true);
      },

      async removeRepository() {
        const slug = this.removing;
        this.$refs.removeDialog.close();
        if (!slug || this.repoSaving) return;
        this.repoSaving = true;
        try {
          await this._save("DELETE", `${repositoryRemoveUrl}?repo_id=${encodeURIComponent(slug)}`);
          this._savedRepositories = this._savedRepositories.filter((repo) => repo.repo_id !== slug);
          this.repositories = this._savedRepositories.map(copyRepository);
        } catch (error) {
          this._restoreRepositories(error);
        } finally {
          this.repoSaving = false;
          this.removing = "";
          this._focusAddRepository();
        }
      },

      addSubscriberLabel(slug) {
        return interpolate(this.labels.addSubscriber, { slug }, true);
      },

      removeSubscriberLabel(person, slug) {
        return interpolate(this.labels.removeSubscriber, { name: person, slug }, true);
      },

      // One subscriber save at a time: another row's save would hand `rowSaving` over before this one ends.
      get subscribersLocked() {
        return this.repoSaving || Boolean(this.rowSaving);
      },

      rowNote(repo) {
        if (!repo.subscribers.length) return "none";
        return repo.subscribers.every((person) => person.warn) ? "ineligible" : "";
      },

      get subscriberExclude() {
        const repo = this.repositories.find((row) => row.repo_id === this.subscriberRepo);
        return (repo?.subscribers ?? []).map((person) => person.id).join(",");
      },

      openSubscriberPicker(slug, trigger = null) {
        if (this.subscribersLocked) return;
        this.closeRepoPicker();
        this.subscriberRepo = slug;
        this.subscriberAnchor = trigger ? this._anchorUnder(trigger) : null;
        this.subscriberPickerOpen = true;
        this._announceOpen();
        this.$nextTick(() => {
          const input = this.$refs.subscriberSearch;
          if (input) {
            input.value = "";
            requestAnimationFrame(() => input.focus({ preventScroll: true }));
          }
          this.$refs.subscriberPickerList?.replaceChildren();
          this.subscriberLoading = false;
        });
      },

      closeSubscriberPicker() {
        this.subscriberPickerOpen = false;
      },

      escapeSubscriberPicker() {
        if (!this.subscriberPickerOpen) return;
        this.closeSubscriberPicker();
        this._focusAddSubscriber(this.subscriberRepo);
      },

      _focusAddSubscriber(slug) {
        // Read before the tick: `$refs` resolves from the clicked element, and a removed chip detaches its button.
        const rows = this.$refs.repositories;
        this.$nextTick(() => {
          const buttons = rows?.querySelectorAll?.("[data-add-subscriber]") ?? [];
          [...buttons].find((button) => button.dataset.addSubscriber === slug)?.focus();
        });
      },

      _setSubscribers(slug, subscribers) {
        this.repositories = this.repositories.map((repo) =>
          repo.repo_id === slug ? { ...repo, subscribers } : repo,
        );
      },

      _savedSubscribers(slug) {
        const saved = this._savedRepositories.find((repo) => repo.repo_id === slug);
        return (saved?.subscribers ?? []).map((person) => ({ ...person }));
      },

      _saveSubscribers(slug, subscribers) {
        this._savedRepositories = this._savedRepositories.map((repo) =>
          repo.repo_id === slug ? { ...repo, subscribers: subscribers.map((person) => ({ ...person })) } : repo,
        );
        this._setSubscribers(slug, this._savedSubscribers(slug));
      },

      _restoreSubscribers(slug, error) {
        this._setSubscribers(slug, this._savedSubscribers(slug));
        this._toastFailure(error);
      },

      async addSubscriber(person) {
        const slug = this.subscriberRepo;
        this.closeSubscriberPicker();
        const repo = this.repositories.find((row) => row.repo_id === slug);
        if (!repo || this.subscribersLocked || repo.subscribers.some((chip) => chip.id === person.id)) return;
        this.rowSaving = slug;
        this._setSubscribers(slug, [...repo.subscribers, { ...person }]);
        try {
          const response = await this._save("POST", subscriberAddUrl, { repo_id: slug, user_id: person.id });
          const chip = await response.json();
          const saved = this._savedSubscribers(slug).filter((other) => other.id !== chip.id);
          this._saveSubscribers(slug, [...saved, chip]);
        } catch (error) {
          this._restoreSubscribers(slug, error);
        } finally {
          this.rowSaving = "";
          this._focusAddSubscriber(slug);
        }
      },

      async removeSubscriber(slug, id) {
        if (this.subscribersLocked) return;
        this.rowSaving = slug;
        try {
          const query = `repo_id=${encodeURIComponent(slug)}&user_id=${encodeURIComponent(id)}`;
          await this._save("DELETE", `${subscriberRemoveUrl}?${query}`);
          this._saveSubscribers(
            slug,
            this._savedSubscribers(slug).filter((person) => person.id !== id),
          );
        } catch (error) {
          this._restoreSubscribers(slug, error);
        } finally {
          this.rowSaving = "";
          this._focusAddSubscriber(slug);
        }
      },
    };
  }

  window.serviceAccountPage = serviceAccountPage;
})();

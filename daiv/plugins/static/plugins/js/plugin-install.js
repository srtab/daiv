/**
 * The source form of a plugin or a marketplace, which follows its fetch, and a plugin's review, which follows the
 * install's.
 */
(function () {
  const { LostConnection, follow, followedFetch, send } = window.workerJob;

  const lostConnection = () => gettext("Couldn’t reach DAIV. Check your connection and fetch again.");

  document.addEventListener("alpine:init", () => {
    Alpine.data("pluginSource", (kind, refusal = "", lostText = lostConnection()) => ({
      ...followedFetch(lostText),
      kind,
      refusal,
      errors: {},

      init() {
        if (this.refusal) this.$nextTick(() => this.$refs.refusal.focus());
        this._watchReturn();
      },

      destroy() {
        this._endFetch();
      },

      get progress() {
        if (!this.source) return gettext("Fetching…");
        return interpolate(gettext("Fetching %(source)s… %(seconds)s s"), this, true);
      },

      async start() {
        if (this.fetching) return;
        this.refusal = "";
        this.errors = {};
        await this._fetch(this.$root.action, new FormData(this.$root), (started) => {
          this.source = started.source;
          this.announcement = interpolate(gettext("Fetching %(source)s"), started, true);
        });
      },

      _focusStart() {
        this.$nextTick(() => this.$refs.submit.focus());
      },

      _refuse({ refusal: text = "", errors = {} }) {
        this._unlock();
        this.refusal = text;
        this.errors = errors;
        const [name] = Object.keys(errors);
        this.$nextTick(() => (name ? this.$root.querySelector(`[name="${name}"]`) : this.$refs.refusal).focus());
      },
    }));

    Alpine.data("pluginReview", () => ({
      installing: false,
      refusal: "",
      errors: {},

      init() {
        this._onPageShow = (event) => event.persisted && (this.installing = false);
        window.addEventListener("pageshow", this._onPageShow);
      },

      destroy() {
        window.removeEventListener("pageshow", this._onPageShow);
      },

      async install() {
        if (this.installing) return;
        const { form } = this.$refs;
        this.installing = true;
        this.refusal = "";
        this.errors = {};
        try {
          const started = await send(form.action, { method: "POST", body: new FormData(form) });
          if (started.errors) {
            this.installing = false;
            this.errors = started.errors;
            const [name] = Object.keys(started.errors);
            this.$nextTick(() => form.elements[name].focus());
            return;
          }
          // The person stopped being an admin, so there is no install to follow.
          if (!started.status_url) {
            window.location.assign(started.url);
            return;
          }
          const outcome = await follow(started.status_url, () => !this.installing);
          if (outcome) window.location.assign(outcome.url);
        } catch (err) {
          if (!(err instanceof LostConnection)) throw err;
          this.installing = false;
          this.refusal = lostConnection();
          this.$nextTick(() => this.$refs.refusal.focus());
        }
      },
    }));
  });
})();

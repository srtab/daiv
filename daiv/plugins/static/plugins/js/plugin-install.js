/**
 * The install pages of a plugin: the source form, which follows the review's fetch, and the review, which follows
 * the install's. A worker fetches; the page asks how it is going, and asking is also how DAIV knows it is still open.
 */
(function () {
  const POLL_MS = 1000;
  const MAX_FAILURES = 3;

  class LostConnection extends Error {}

  async function send(url, options = {}) {
    let response;
    try {
      response = await fetch(url, { ...options, headers: { Accept: "application/json" } });
      if (response.status === 204) return {};
      return await response.json();
    } catch (err) {
      throw new LostConnection();
    }
  }

  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  /** The fetch's outcome, once it has one; null when `isStopped` says nobody waits for it anymore. */
  async function follow(url, isStopped) {
    let failures = 0;
    while (!isStopped()) {
      await wait(POLL_MS * 2 ** failures);
      if (isStopped()) return null;
      try {
        const state = await send(url);
        if (state.status !== "running") return state;
        failures = 0;
      } catch (err) {
        failures += 1;
        if (failures >= MAX_FAILURES) throw err;
      }
    }
    return null;
  }

  const lostConnection = () => gettext("Couldn’t reach DAIV. Check your connection and fetch again.");

  document.addEventListener("alpine:init", () => {
    Alpine.data("pluginSource", (kind, refusal = "") => ({
      kind,
      fetching: false,
      seconds: 0,
      source: "",
      announcement: "",
      refusal,
      errors: {},
      _attempt: null,

      init() {
        if (this.refusal) this.$nextTick(() => this.$refs.refusal.focus());
        this._onPageShow = (event) => event.persisted && this._unlock();
        window.addEventListener("pageshow", this._onPageShow);
      },

      destroy() {
        window.removeEventListener("pageshow", this._onPageShow);
        this._unlock();
      },

      get progress() {
        if (!this.source) return gettext("Fetching…");
        return interpolate(gettext("Fetching %(source)s… %(seconds)s s"), this, true);
      },

      async start() {
        if (this.fetching) return;
        const body = new FormData(this.$root);
        const attempt = { csrf: body.get("csrfmiddlewaretoken"), over: false, cancelUrl: "" };
        this._lock(attempt);
        try {
          const started = await send(this.$root.action, { method: "POST", body });
          if (!started.status_url) {
            if (!attempt.over) this._refuse(started);
            return;
          }
          attempt.cancelUrl = started.cancel_url;
          if (attempt.over) {
            this._stop(attempt);
            return;
          }
          this.source = started.source;
          this.announcement = interpolate(gettext("Fetching %(source)s"), started, true);
          const outcome = await follow(started.status_url, () => attempt.over);
          if (!outcome) return;
          if (outcome.status === "done") {
            clearInterval(this._timer);
            this.announcement = outcome.name;
            window.location.assign(outcome.url);
          } else {
            this._refuse(outcome);
          }
        } catch (err) {
          if (!(err instanceof LostConnection)) throw err;
          if (!attempt.over) this._refuse({ refusal: lostConnection() });
        }
      },

      cancel() {
        const attempt = this._attempt;
        this._unlock();
        if (attempt?.cancelUrl) this._stop(attempt);
        this.$nextTick(() => this.$refs.submit.focus());
      },

      _stop({ cancelUrl, csrf }) {
        // Lost, the cancel only leaves the worker to finish a fetch nobody reads.
        send(cancelUrl, { method: "POST", body: new URLSearchParams({ csrfmiddlewaretoken: csrf }) }).catch(() => {});
      },

      _lock(attempt) {
        const startedAt = Date.now();
        this._attempt = attempt;
        this.fetching = true;
        this.source = "";
        this.seconds = 0;
        this.refusal = "";
        this.errors = {};
        this._timer = setInterval(() => (this.seconds = Math.floor((Date.now() - startedAt) / 1000)), 1000);
      },

      _unlock() {
        clearInterval(this._timer);
        if (this._attempt) this._attempt.over = true;
        this._attempt = null;
        this.fetching = false;
        this.announcement = "";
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

/**
 * Follows what a worker does for a page, by asking its URL until it no longer answers `{"status": "running"}`:
 * `window.workerJob`, for the install pages, the plugin page and the marketplace pages. A worker fetches; asking is
 * also how DAIV knows that the page is still open.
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

  /** The job's outcome, once it has one; null when `isStopped` says nobody waits for it anymore. */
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

  /** The outcome of a refresh, as `follow` gives it; null too once the connection is lost, which a toast says. */
  async function followRefresh(url, isStopped) {
    try {
      return await follow(url, isStopped);
    } catch (err) {
      if (!(err instanceof LostConnection)) throw err;
      window.showToast(gettext("Couldn’t reach DAIV. Refresh again."), "error");
      return null;
    }
  }

  /**
   * What a component that starts a fetch and follows it to its review shares: the timer, the cancel and the refusal.
   * It calls `_fetch`, and has `_refuse(answer)`, which shows why there is no review, and `_focusStart()`, which puts
   * the focus back where the fetch started.
   */
  const followedFetch = (lostText) => ({
    fetching: false,
    seconds: 0,
    source: "",
    announcement: "",
    _attempt: null,
    _timer: null,
    _onPageShow: null,

    _watchReturn() {
      this._onPageShow = (event) => event.persisted && this._unlock();
      window.addEventListener("pageshow", this._onPageShow);
    },

    _endFetch() {
      window.removeEventListener("pageshow", this._onPageShow);
      this._unlock();
    },

    /** Post `body` to `url`, and follow the fetch that starts. `onStarted` gets the first answer. */
    async _fetch(url, body, onStarted) {
      const attempt = { csrf: body.get("csrfmiddlewaretoken"), over: false, cancelUrl: "" };
      this._lock(attempt);
      try {
        const started = await send(url, { method: "POST", body });
        if (!started.status_url) {
          if (!attempt.over) this._refuse(started);
          return;
        }
        attempt.cancelUrl = started.cancel_url;
        if (attempt.over) {
          this._stop(attempt);
          return;
        }
        onStarted(started);
        const outcome = await follow(started.status_url, () => attempt.over);
        if (!outcome || attempt.over) return;
        if (outcome.status === "done") {
          clearInterval(this._timer);
          this.announcement = outcome.name;
          window.location.assign(outcome.url);
        } else {
          this._refuse(outcome);
        }
      } catch (err) {
        if (!(err instanceof LostConnection)) throw err;
        if (!attempt.over) this._refuse({ refusal: lostText });
      }
    },

    cancel() {
      this._abandon();
      this._focusStart();
    },

    _abandon() {
      const attempt = this._attempt;
      this._unlock();
      if (attempt?.cancelUrl) this._stop(attempt);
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
      this._timer = setInterval(() => (this.seconds = Math.floor((Date.now() - startedAt) / 1000)), 1000);
    },

    _unlock() {
      clearInterval(this._timer);
      if (this._attempt) this._attempt.over = true;
      this._attempt = null;
      this.fetching = false;
      this.announcement = "";
    },
  });

  window.workerJob = { LostConnection, follow, followRefresh, followedFetch, send };
})();

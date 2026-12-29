/**
 * Follows what a worker does for a page, by asking its URL until it no longer answers `{"status": "running"}`:
 * `window.workerJob`, for the install pages, the plugin page and the marketplace pages.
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

  window.workerJob = { LostConnection, follow, followRefresh, send };
})();

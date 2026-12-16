/**
 * Rewrites each session's age in the sidebar (`<time data-age>`) once a minute and when a hidden tab is shown again,
 * in the wordings the server rendered it with (`#age-formats`, from `session_tags.age_formats`).
 */
(() => {
  const MINUTE = 60_000;

  function wording(formats, ms) {
    const seconds = Math.floor(ms / 1000);
    if (seconds < 60) return formats.now;
    const [, unit, format] = formats.units.find(([below]) => seconds < below) ?? [null, 365 * 86_400, formats.years];
    return format.replace("%(count)d", Math.floor(seconds / unit));
  }

  function tick() {
    const source = document.getElementById("age-formats");
    if (!source) return;
    const formats = JSON.parse(source.textContent);
    for (const time of document.querySelectorAll("time[data-age]")) {
      time.textContent = wording(formats, Date.now() - Date.parse(time.dateTime));
    }
  }

  setInterval(tick, MINUTE);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) tick();
  });
})();

/**
 * `cssTime(name)`: a time token from input.css's `:root` (`--motion-fast`, `--loading-delay`) in
 * milliseconds, for scripts that wait out a transition. The minified stylesheet writes `240ms` as
 * `.24s`, so the unit decides the scale; anything unreadable is 0.
 */
window.cssTime = function (name) {
  const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  const amount = parseFloat(value);
  if (!Number.isFinite(amount)) return 0;
  return value.endsWith("ms") ? amount : amount * 1000;
};

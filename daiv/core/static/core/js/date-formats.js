// Reads only which parts a named format shows; Intl orders and punctuates them for the language.
(function () {
  const PARTS = {
    d: ["day", "2-digit"],
    j: ["day", "numeric"],
    D: ["weekday", "short"],
    l: ["weekday", "long"],
    m: ["month", "2-digit"],
    n: ["month", "numeric"],
    M: ["month", "short"],
    F: ["month", "long"],
    y: ["year", "2-digit"],
    Y: ["year", "numeric"],
    H: ["hour", "2-digit"],
    G: ["hour", "numeric"],
    i: ["minute", "2-digit"],
  };

  const lang = globalThis.document?.documentElement?.lang || "en";
  globalThis.PAGE_LANG = lang;

  const countFormat = new Intl.NumberFormat(lang);

  // Writes every number in `counts` in the page's number format: pass an id or a code as a string.
  globalThis.interpolateCounts = function (template, counts) {
    const shown = Object.entries(counts).map(([key, value]) => [
      key,
      typeof value === "number" ? countFormat.format(value) : value,
    ]);
    return interpolate(template, Object.fromEntries(shown), true);
  };

  globalThis.namedDateFormat = function (name, extra = {}) {
    const format = String(get_format(name));
    const options = {};
    for (let i = 0; i < format.length; i += 1) {
      if (format[i] === "\\") {
        i += 1;
        continue;
      }
      const part = PARTS[format[i]];
      if (part) options[part[0]] = part[1];
    }
    if (options.hour) options.hourCycle = "h23";
    return new Intl.DateTimeFormat(lang, { ...options, ...extra });
  };
})();

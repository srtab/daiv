(function () {
  function toolFilterFromSwitches({ names, on, keepNewOn }) {
    const onSet = new Set(on);
    const onNames = names.filter((name) => onSet.has(name));
    const offNames = names.filter((name) => !onSet.has(name));
    if (!keepNewOn) return { mode: "allow", items: onNames };
    if (!offNames.length) return { mode: "none", items: [] };
    return { mode: "block", items: offNames };
  }

  function switchesFromToolFilter({ mode, items, names }) {
    const stored = new Set(items);
    if (mode === "allow") return { on: names.filter((name) => stored.has(name)), keepNewOn: false };
    if (mode === "block") return { on: names.filter((name) => !stored.has(name)), keepNewOn: true };
    return { on: [...names], keepNewOn: true };
  }

  window.toolFilterFromSwitches = toolFilterFromSwitches;
  window.switchesFromToolFilter = switchesFromToolFilter;
})();

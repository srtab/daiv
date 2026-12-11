(function () {
  function withOwner(href, owner) {
    const hashAt = href.indexOf("#");
    const hash = hashAt === -1 ? "" : href.slice(hashAt);
    const rest = hashAt === -1 ? href : href.slice(0, hashAt);
    const queryAt = rest.indexOf("?");
    const path = queryAt === -1 ? rest : rest.slice(0, queryAt);
    const pairs = queryAt === -1 ? [] : rest.slice(queryAt + 1).split("&").filter(Boolean);
    const kept = pairs.filter((pair) => !["owner", "page"].includes(pair.split("=")[0]));
    if (owner !== null && owner !== undefined) kept.push(`owner=${encodeURIComponent(owner)}`);
    return path + (kept.length ? `?${kept.join("&")}` : "") + hash;
  }

  function ownerPicker({ href }) {
    return {
      open: false,
      _announceOpen: null,
      init() {
        this._announceOpen = surfaceGroup.join(() => {
          this.open = false;
        });
      },
      toggle() {
        this.open = !this.open;
        if (this.open) this._announceOpen();
      },
      pick(owner) {
        window.location.href = withOwner(href, owner);
      },
      addUser(user) {
        this.pick(String(user.id));
      },
    };
  }

  window.withOwner = withOwner;
  document.addEventListener("alpine:init", () => Alpine.data("ownerPicker", ownerPicker));
})();

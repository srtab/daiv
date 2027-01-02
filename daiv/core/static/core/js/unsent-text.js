/**
 * The text a person left unsent in a page's message box, kept in this browser only, one entry per
 * person and page: `daiv.unsent.<user id>.<page>`.
 *
 * It lasts until the page forgets it or the person signs out, which a submit of their
 * `data-signs-out="<user id>"` form does. Signing out also writes `daiv.unsent-signed-out.<user id>`:
 * a page still open in another tab finds it changed since it loaded, and keeps nothing more.
 *
 *     this._unsent = new UnsentText(userId, threadId || "new");
 *     box = this._unsent.text;      // what was left here
 *     this._unsent.keep(box);       // the box changed; empty deletes the entry
 *     this._unsent.settle(box);     // the message left the box, by being sent
 */
(() => {
  const entriesOf = (userId) => `daiv.unsent.${userId}.`;
  const signedOutKey = (userId) => `daiv.unsent-signed-out.${userId}`;

  // Blocked or full storage only means the text is not kept.
  const attempt = (use) => {
    try {
      return use(window.localStorage);
    } catch {
      return null;
    }
  };

  class UnsentText {
    constructor(userId, page) {
      this._userId = userId;
      this._key = entriesOf(userId) + page;
      this._signedOutAt = this._readSignedOut();
      this.text = attempt((storage) => storage.getItem(this._key)) || "";
    }

    _readSignedOut() {
      return attempt((storage) => storage.getItem(signedOutKey(this._userId)));
    }

    keep(text) {
      if (text === this.text) return;
      this.text = text;
      if (this._readSignedOut() !== this._signedOutAt) return;
      attempt((storage) => (text ? storage.setItem(this._key, text) : storage.removeItem(this._key)));
    }

    /** As `keep`, unless another tab of this page has kept its own text since. */
    settle(text) {
      if (attempt((storage) => storage.getItem(this._key)) === this.text) this.keep(text);
      else this.text = text;
    }

    /** Keep the text, now and from here on, for another page of the same person. */
    moveTo(page) {
      const { text } = this;
      this.settle("");
      this._key = entriesOf(this._userId) + page;
      this.keep(text);
    }

    static signOut(userId) {
      attempt((storage) => {
        const kept = Object.keys(storage).filter((key) => key.startsWith(entriesOf(userId)));
        for (const key of kept) storage.removeItem(key);
        storage.setItem(signedOutKey(userId), String(Date.now()));
      });
    }
  }

  window.UnsentText = UnsentText;

  document.addEventListener("submit", (event) => {
    const userId = event.target.dataset.signsOut;
    if (userId) UnsentText.signOut(userId);
  });
})();

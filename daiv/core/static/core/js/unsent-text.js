/**
 * The text a person left unsent in a page's message box, kept in this browser only under
 * `daiv.unsent.<user id>.<page>`, and each message on its way from there under
 * `daiv.unsent.<user id>.<page>.<message id>`, until the server answers for it.
 *
 * A message that comes back joins the top of the box, in the order the messages were sent. It is `unsure` while
 * nothing tells that the server did not take it, as one a closed or reloaded page left on its way is.
 *
 *     unsent = new UnsentText(userId, threadId || "new");
 *     box = unsent.text;                         // what the box holds, after any call below too
 *     unsent.keep(box);                          // the box changed; empty deletes the entry
 *     unsent.send({ id, threadId, text });       // the box's text leaves it as a message
 *     unsent.accepted(id);                       // the server took it, wherever its text is by now
 *     unsent.refused(id, { unsure });            // it comes back
 *
 * Signing out deletes a person's entries, once it happened: a submit of their `data-signs-out="<user id>"` form
 * only writes `daiv.unsent-signing-out.<user id>`, and the next page not signed in as them deletes. This file's
 * script tag says who is signed in, in `data-user-id`. Deleting also writes `daiv.unsent-signed-out.<user id>`: a
 * page still open in another tab finds it changed since it loaded, and keeps nothing more.
 */
(() => {
  const GAP = "\n\n";
  const SIGNING_OUT = "daiv.unsent-signing-out.";
  // A page signed in this soon after the submit may have loaded before the sign-out reached the server.
  const SIGN_OUT_TAKES_MS = 60000;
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
  const read = (key) => attempt((storage) => storage.getItem(key)) ?? "";
  const erase = (key) => attempt((storage) => storage.removeItem(key));
  const keysUnder = (storage, prefix) => Object.keys(storage).filter((key) => key.startsWith(prefix));

  // Returns what is stored now. Erasing first leaves no older version behind when the text does not fit.
  const write = (key, text) => {
    erase(key);
    return (text && attempt((storage) => (storage.setItem(key, text), text))) || "";
  };

  class UnsentText {
    constructor(userId, page) {
      this._userId = userId;
      this._signedOutAt = this._readSignedOut();
      this._key = entriesOf(userId) + page;
      this._stored = read(this._key);
      this.text = this._stored;
      // In the order they were sent.
      this._messages = this._readMessages();
      for (const message of this._messages.filter((message) => !message.returned)) this._putBack(message);
    }

    /** The messages back in the box that the server may have taken. */
    get unsure() {
      return this._messages.filter((message) => message.returned && message.unsure);
    }

    keep(text) {
      if (text === this.text) return;
      this.text = text;
      if (!text) this._forgetReturned();
      this._saveBox();
    }

    send(message) {
      this.clear();
      const sent = { ...message, sentAt: Date.now(), unsure: true, returned: false };
      this._messages.push(sent);
      this._saveMessage(sent);
    }

    accepted(id) {
      const message = this._find(id);
      if (!message) return;
      const { returned, below } = this._split();
      this._forget(message);
      if (!returned.includes(message)) return;
      this._fill(returned, below);
      this._saveBoxUnlessTypedElsewhere();
    }

    refused(id, { unsure }) {
      const message = this._find(id);
      message.unsure = unsure;
      this._putBack(message);
      this._saveBox();
    }

    /** A message the server took and gave back: it was sent before any still on its way. */
    takeBack(message) {
      const first = { ...message, sentAt: 0, unsure: false, returned: false };
      this._messages.unshift(first);
      this._putBack(first);
      this._saveBox();
    }

    /** The box's text left it for good. */
    clear() {
      this._forgetReturned();
      this.text = "";
      this._saveBoxUnlessTypedElsewhere();
    }

    /** Keep everything, now and from here on, for another page of the same person. */
    moveTo(page) {
      const { text, _messages: messages } = this;
      for (const message of messages) this._forget(message);
      this.text = "";
      this._saveBoxUnlessTypedElsewhere();
      this._key = entriesOf(this._userId) + page;
      this._messages = messages;
      this.text = text;
      this._saveBox();
      for (const message of messages) this._saveMessage(message);
    }

    _find(id) {
      return this._messages.find((message) => message.id === id);
    }

    _forget(message) {
      this._messages = this._messages.filter((other) => other !== message);
      erase(`${this._key}.${message.id}`);
    }

    _forgetReturned() {
      for (const message of this._messages.filter((message) => message.returned)) this._forget(message);
    }

    /** The returned messages the box still starts with, and what is below them. */
    _split() {
      const returned = [];
      let below = this.text;
      for (const message of this._messages.filter((message) => message.returned)) {
        if (below !== message.text && !below.startsWith(message.text + GAP)) continue;
        returned.push(message);
        below = below.slice(message.text.length + GAP.length);
      }
      return { returned, below };
    }

    _fill(returned, below) {
      const onTop = this._messages.filter((message) => returned.includes(message)).map((message) => message.text);
      this.text = [...onTop, below].filter((part) => part.trim()).join(GAP);
    }

    _putBack(message) {
      const { returned, below } = this._split();
      message.returned = true;
      this._fill([...returned, message], below);
    }

    get _keeps() {
      return this._readSignedOut() === this._signedOutAt;
    }

    _readSignedOut() {
      return attempt((storage) => storage.getItem(signedOutKey(this._userId)));
    }

    _readMessages() {
      const entries = attempt((storage) =>
        keysUnder(storage, `${this._key}.`).map((key) => JSON.parse(storage.getItem(key))),
      );
      return (entries ?? []).sort((a, b) => a.sentAt - b.sentAt);
    }

    _saveMessage(message) {
      if (this._keeps) write(`${this._key}.${message.id}`, JSON.stringify(message));
    }

    _saveBox() {
      if (!this._keeps) return;
      this._stored = write(this._key, this.text);
      for (const message of this._messages.filter((message) => message.returned)) this._saveMessage(message);
    }

    _saveBoxUnlessTypedElsewhere() {
      if (read(this._key) === this._stored) this._saveBox();
    }
  }

  window.UnsentText = UnsentText;

  const deleteEntries = (userId) =>
    attempt((storage) => {
      for (const key of keysUnder(storage, entriesOf(userId))) storage.removeItem(key);
      storage.setItem(signedOutKey(userId), String(Date.now()));
    });

  const signedInAs = document.currentScript?.dataset.userId;
  for (const key of attempt((storage) => keysUnder(storage, SIGNING_OUT)) ?? []) {
    const userId = key.slice(SIGNING_OUT.length);
    if (userId !== signedInAs) deleteEntries(userId);
    else if (Date.now() - read(key) < SIGN_OUT_TAKES_MS) continue;
    erase(key);
  }

  document.addEventListener("submit", (event) => {
    const userId = event.target.dataset.signsOut;
    // Storage too full for the note can't tell the next page, so the texts go now.
    if (userId && !write(SIGNING_OUT + userId, String(Date.now()))) deleteEntries(userId);
  });
})();

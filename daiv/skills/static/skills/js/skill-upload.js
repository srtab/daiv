/**
 * The upload form of a skill: it checks a ZIP when it is chosen and uploads the same file once it passed. The server
 * words and renders every answer (`skills/uploads.py`), one for each scope the person may choose, so a switch of "Who
 * it's for" shows the other one at once. The file stays here, so nobody chooses it twice.
 */
(function () {
  /** The answer, or `null` when DAIV can't be reached. */
  async function post(url, body) {
    try {
      const response = await fetch(url, { method: "POST", body, headers: { Accept: "application/json" } });
      return await response.json();
    } catch {
      return null;
    }
  }

  document.addEventListener("alpine:init", () => {
    Alpine.data("skillUpload", (checkUrl, maxBytes, scope) => ({
      step: "empty",
      scope,
      answers: null,
      over: false,
      uploading: false,
      file: null,
      failure: "",

      init() {
        // Why an upload failed is about the scope it was for.
        this.$watch("scope", () => this.answers && (this.failure = ""));
        this._onPageShow = (event) => event.persisted && (this.uploading = false);
        window.addEventListener("pageshow", this._onPageShow);
      },

      destroy() {
        window.removeEventListener("pageshow", this._onPageShow);
      },

      get answer() {
        return this.answers?.[this.scope] ?? null;
      },

      get state() {
        if (!this.answer) return this.step;
        return this.answer.passed ? "passed" : "refused";
      },

      get result() {
        return this.answer?.result ?? "";
      },

      get notices() {
        return this.answer?.notices ?? "";
      },

      get button() {
        return this.answer?.button ?? "";
      },

      get progress() {
        return this.file ? interpolate(gettext("Checking %(file)s…"), { file: this.file.name }, true) : "";
      },

      choose() {
        // Emptied first, or choosing the same file again changes nothing and fires no event.
        this.$refs.input.value = "";
        this.$refs.input.click();
      },

      chooseAnother() {
        this._reset();
        this.$nextTick(() => this.$refs.box.focus());
        this.choose();
      },

      async take([file]) {
        if (!file || this.uploading) return;
        this._reset();
        this.file = file;
        this.step = "checking";
        const body = new FormData();
        body.append("csrfmiddlewaretoken", new FormData(this.$root).get("csrfmiddlewaretoken"));
        // One byte over the limit is enough to be refused for its size, and no proxy answers for DAIV.
        body.append("zip", file.slice(0, maxBytes + 1), file.name);
        const answer = await post(checkUrl, body);
        if (Alpine.raw(this.file) !== file) return;
        if (answer) return this._show(answer);
        this.step = "unchecked";
        this._fail();
      },

      async upload() {
        if (this.state === "unchecked") return this.take([Alpine.raw(this.file)]);
        if (this.state !== "passed" || this.uploading) return;
        // Before the form locks: a disabled control isn't sent.
        const body = new FormData(this.$root);
        this.uploading = true;
        this.failure = "";
        body.append("zip", Alpine.raw(this.file), this.file.name);
        const answer = await post(this.$root.action, body);
        if (answer?.url) {
          window.location.assign(answer.url);
          return;
        }
        this.uploading = false;
        if (answer) this._show(answer);
        else this._fail();
      },

      _reset() {
        Object.assign(this, { step: "empty", file: null, answers: null, failure: "" });
      },

      _show({ answers, failure }) {
        // Someone who stopped being an admin gets no answer for everyone.
        if (!answers[this.scope]) this.scope = "user";
        Object.assign(this, { answers, failure });
        if (this.answer.zip_at_fault) this.$refs.needs.open = true;
        this.$nextTick(() => (failure ? this.$refs.failure : this.$refs.result).focus());
      },

      _fail() {
        this.failure = gettext("Couldn’t reach DAIV. Check your connection and upload again.");
        this.$nextTick(() => this.$refs.failure.focus());
      },
    }));
  });
})();

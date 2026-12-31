/**
 * "Accounts that count": the search, and the switches. A switch posts the state it asks for, and the server answers with
 * the HTML of the lists for the same search and page, where the account may have moved to the other list.
 */

const { swapResults } = window.createResultsSwap("account-lists", {
    errorMessage: gettext("Couldn’t update the accounts. Check your connection and try again."),
    onUrlChanged: () => window.dispatchEvent(new CustomEvent("impact-accounts:url-changed")),
});

document.addEventListener("htmx:afterSwap", ({ target }) => {
    if (target.id !== "account-lists") return;
    const matches = target.querySelector("[data-matches]")?.textContent ?? "";
    document.getElementById("account-matches").textContent = matches;
});

document.addEventListener("alpine:init", () => {
    const SAVED = {
        account: {
            true: gettext("%(name)s counts now, before and since DAIV."),
            false: gettext("%(name)s is left out now, before and since DAIV."),
        },
        author: {
            true: gettext("Commits by %(name)s count as added by people now."),
            false: gettext("Commits by %(name)s no longer count as added by people."),
        },
    };
    const NOT_SAVED = {
        true: gettext("Couldn’t save. Nothing changed: %(name)s still counts."),
        false: gettext("Couldn’t save. Nothing changed: %(name)s is still left out."),
    };

    Alpine.data("impactAccounts", (csrfToken) => ({
        q: "",
        saving: false,

        init() {
            this.readUrl();
        },

        readUrl() {
            this.q = new URLSearchParams(window.location.search).get("q") || "";
        },

        search() {
            const q = this.q.trim();
            swapResults(window.location.pathname + (q ? "?" + new URLSearchParams({ q }) : ""));
        },

        async press(event) {
            const button = event.target.closest('[role="switch"]');
            const lists = document.getElementById("account-lists");
            const isSwapping = () => lists.classList.contains("results--loading");
            if (!button || this.saving || isSwapping()) return;
            const { url, name, kind } = button.dataset;
            const counted = button.getAttribute("aria-checked") === "true";
            const search = window.location.search;

            this.saving = true;
            button.setAttribute("aria-disabled", "true");
            const answer = await window.fetchHtml(url + search, {
                method: "POST",
                headers: { "X-CSRFToken": csrfToken },
                body: new URLSearchParams({ counts: String(!counted) }),
            });
            while (isSwapping()) await new Promise((resolve) => setTimeout(resolve, 50));
            this.saving = false;
            button.removeAttribute("aria-disabled");

            if (!answer) {
                window.showToast(interpolate(NOT_SAVED[counted], { name }, true), "error");
                return;
            }
            if (window.location.search !== search) {
                swapResults(window.location.pathname + window.location.search, { push: false });
            } else {
                const hadFocus = document.activeElement === button || document.activeElement === document.body;
                lists.replaceChildren(...answer.body.childNodes);
                if (hadFocus) (document.getElementById(button.id) ?? lists).focus();
            }
            window.showToast(interpolate(SAVED[kind][!counted], { name }, true), "success");
        },
    }));
});

/**
 * Sends the docs' Umami events that pageviews miss: links to other sites, copied code blocks and searches.
 */
const track = (name, data) => window.umami?.track(name, data);

for (const type of ["click", "auxclick"]) {
    document.addEventListener(type, (event) => {
        const link = event.target.closest("a[href]");
        if (event.button > 1 || !link?.protocol?.startsWith("http") || link.host === location.host) return;
        track("outbound-link", { url: link.href });
    });
}

document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-clipboard-target]");
    const code = button && document.querySelector(button.dataset.clipboardTarget);
    if (code) track("code-copy", { code: code.textContent.replace(/\s+/g, " ").trim().slice(0, 100) });
});

let searchTimer;
let lastQuery = "";
document.addEventListener("input", (event) => {
    const input = event.target;
    if (!input.matches('[data-md-component="search-query"]')) return;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
        const query = input.value.trim().toLowerCase().slice(0, 50);
        if (query.length < 2 || query === lastQuery) return;
        lastQuery = query;
        // The result list renders 10 at a time as it scrolls; only the "N matching documents" line holds the total.
        const results = Number.parseInt(document.querySelector(".md-search-result__meta")?.textContent, 10) || 0;
        track("docs-search", { query, results });
    }, 1000);
});

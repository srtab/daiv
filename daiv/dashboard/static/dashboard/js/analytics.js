/**
 * Sends the public pages' Umami events that pageviews miss: links to other sites, the demo video and the FAQ.
 */
const track = (name, data) => window.umami?.track(name, data);

for (const type of ["click", "auxclick"]) {
    document.addEventListener(type, (event) => {
        const link = event.target.closest("a[href]");
        if (event.button > 1 || !link?.protocol?.startsWith("http") || link.host === location.host) return;
        track("outbound-link", { url: link.href });
    });
}

const video = document.querySelector(".landing-demo__media");
if (video) {
    video.addEventListener("play", () => track("demo-video-play"), { once: true });
    video.addEventListener("timeupdate", function halfway() {
        if (Number.isNaN(video.duration) || video.currentTime < video.duration / 2) return;
        video.removeEventListener("timeupdate", halfway);
        track("demo-video-halfway");
    });
    video.addEventListener("ended", () => track("demo-video-ended"), { once: true });
}

for (const item of document.querySelectorAll(".landing-faq__item")) {
    item.addEventListener("toggle", () => {
        if (item.open) track("faq-open", { question: item.querySelector("summary").textContent.trim() });
    });
}

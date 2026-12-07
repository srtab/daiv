/**
 * Rewrites each schedule's next-run countdown (`<time data-countdown>`) once a minute, in the wordings the server
 * rendered it with (`#schedule-countdown-formats`), so it keeps reading true without a reload.
 */
const MINUTE = 60_000;

function wording(formats, ms) {
    const total = Math.floor(ms / MINUTE);
    if (total < 1) return formats.due;
    const values = { days: Math.floor(total / 1440), hours: Math.floor((total % 1440) / 60), minutes: total % 60 };
    const format = values.days ? formats.days : values.hours ? formats.hours : formats.minutes;
    return format.replace(/%\((\w+)\)d/g, (_, key) => values[key]);
}

function tick() {
    const source = document.getElementById("schedule-countdown-formats");
    if (!source) return;
    const formats = JSON.parse(source.textContent);
    for (const time of document.querySelectorAll("time[data-countdown]")) {
        time.textContent = wording(formats, Date.parse(time.dateTime) - Date.now());
    }
}

setInterval(tick, MINUTE);

(function () {
  const PAGE_LANG = document.documentElement?.lang || "en";
  const COUNT_FORMAT = new Intl.NumberFormat(PAGE_LANG);
  const TOOLTIP_DATE = namedDateFormat("MONTH_DAY_FORMAT", PAGE_LANG, { weekday: "short" });
  const TICK_DATE = namedDateFormat("MONTH_DAY_FORMAT", PAGE_LANG);

  // ISO date strings ("YYYY-MM-DD") parse as UTC midnight; formatting one
  // then shifts the day back for users west of UTC. Build a local-time Date so
  // the displayed day matches the server-side TruncDate bucket.
  function parseLocalDate(s) {
    const parts = String(s).split("-");
    if (parts.length !== 3) return new Date(s);
    const [y, m, d] = parts.map(Number);
    return new Date(y, m - 1, d);
  }

  function renderFallback(message) {
    const container = document.querySelector(".skill-usage-chart");
    if (!container) return;
    container.innerHTML = "";
    const p = document.createElement("p");
    p.className = "skill-usage-chart-fallback";
    p.textContent = message;
    container.appendChild(p);
  }

  let retries = 0;
  function init() {
    if (typeof Chart === "undefined") {
      // Chart.js still loading — retry briefly. Cap at ~3s so a blocked CDN
      // (network policy, ad-blocker, air-gap) doesn't leak an endless timer.
      if (++retries < 60) {
        setTimeout(init, 50);
        return;
      }
      console.warn("skill-usage-chart: Chart.js failed to load");
      renderFallback(gettext("Chart library could not be loaded."));
      return;
    }
    const dataNode = document.getElementById("skill-usage-data");
    const canvas = document.getElementById("skill-usage-canvas");
    if (!dataNode || !canvas) return;

    let series;
    try {
      series = JSON.parse(dataNode.textContent);
    } catch (err) {
      console.warn("skill-usage-chart: data parse failed", err);
      renderFallback(gettext("Usage data could not be parsed."));
      return;
    }

    const style = getComputedStyle(canvas);
    const token = function (name) { return style.getPropertyValue("--color-" + name).trim(); };
    const barHover = token("text-muted");
    const barColor = Chart.helpers.color(barHover).alpha(0.4).rgbString();
    const tickColor = token("text-faint");
    const gridColor = token("border");
    const tooltipBg = token("surface-2");
    const tooltipFg = token("text");
    const fontFamily = style.fontFamily || "Geist, sans-serif";

    Chart.defaults.font.family = fontFamily;
    Chart.defaults.locale = PAGE_LANG;
    Chart.defaults.color = tickColor;

    const labels = series.map(function (entry) { return entry.day; });
    const values = series.map(function (entry) { return entry.count; });

    try {
      new Chart(canvas, {
        type: "bar",
        data: {
          labels: labels,
          datasets: [{
            data: values,
            backgroundColor: barColor,
            hoverBackgroundColor: barHover,
            borderWidth: 0,
            borderRadius: 2,
            maxBarThickness: 14,
          }],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          plugins: {
            legend: { display: false },
            tooltip: {
              backgroundColor: tooltipBg,
              titleColor: tooltipFg,
              bodyColor: tooltipFg,
              displayColors: false,
              padding: 8,
              cornerRadius: 6,
              callbacks: {
                title: function (items) {
                  return TOOLTIP_DATE.format(parseLocalDate(items[0].label));
                },
                label: function (item) {
                  const n = item.parsed.y;
                  const label = ngettext("%(count)s invocation", "%(count)s invocations", n);
                  return interpolate(label, { count: COUNT_FORMAT.format(n) }, true);
                },
              },
            },
          },
          scales: {
            x: {
              grid: { display: false },
              ticks: {
                color: tickColor,
                maxRotation: 0,
                autoSkip: true,
                autoSkipPadding: 12,
                callback: function (value, index) {
                  if (index % 5 !== 0 && index !== labels.length - 1) return "";
                  return TICK_DATE.format(parseLocalDate(labels[index]));
                },
              },
            },
            y: {
              beginAtZero: true,
              ticks: { color: tickColor, precision: 0, maxTicksLimit: 4 },
              grid: { color: gridColor, drawTicks: false },
              border: { display: false },
            },
          },
        },
      });
    } catch (err) {
      console.warn("skill-usage-chart: render failed", err);
      renderFallback(gettext("Chart could not be rendered."));
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();

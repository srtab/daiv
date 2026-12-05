(() => {
  const getMarkedParse = () => {
    const m = window.marked;

    if (typeof m?.parse === "function") return m.parse.bind(m);
    if (typeof m === "function") return m;

    return null;
  };

  const ready = () =>
    typeof getMarkedParse() === "function" &&
    typeof window.hljs?.highlightElement === "function" &&
    typeof window.DOMPurify?.sanitize === "function";

  const escapeHtml = (s) =>
    String(s ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;");

  const fallback = (raw) =>
    String(raw ?? "")
      .split(/\n{2,}/)
      .map((p) => `<p>${escapeHtml(p).replaceAll("\n", "<br>")}</p>`)
      .join("");

  const isLocalResource = (value) => {
    try {
      const url = new URL(value, window.location.href);
      return url.protocol === "data:" || url.protocol === "blob:" || url.origin === window.location.origin;
    } catch {
      return false;
    }
  };

  // Agent output is untrusted: a resource it points at another origin is fetched by every viewer's browser.
  const confineResources = (node) => {
    if (node.nodeType !== 1) return;

    if (["src", "poster"].some((attr) => node.hasAttribute(attr) && !isLocalResource(node.getAttribute(attr)))) {
      node.remove();
      return;
    }
    if (node.hasAttribute("background") && !isLocalResource(node.getAttribute("background"))) {
      node.removeAttribute("background");
    }
    if ((node.tagName === "A" || node.tagName === "AREA") && node.hasAttribute("target")) {
      node.setAttribute("rel", "noopener noreferrer");
    }
  };

  let hooksInstalled = false;

  const sanitize = (html) => {
    if (!hooksInstalled) {
      window.DOMPurify.addHook("afterSanitizeAttributes", confineResources);
      hooksInstalled = true;
    }

    return window.DOMPurify.sanitize(html, {
      USE_PROFILES: { html: true },
      ADD_ATTR: ["target", "rel", "class"],
      FORBID_TAGS: ["style", "form", "input", "button", "iframe", "object", "embed"],
      // Both can name an external URL the hook cannot vet in one attribute check.
      FORBID_ATTR: ["style", "srcset"],
    });
  };

  const highlightAll = (html) => {
    const tmpl = document.createElement("template");
    tmpl.innerHTML = html;

    tmpl.content.querySelectorAll("pre > code").forEach((el) => {
      try {
        window.hljs.highlightElement(el);
      } catch (err) {
        console.warn("chat-markdown: highlight failed, leaving plain", err);
      }
    });

    return tmpl.innerHTML;
  };

  window.renderMarkdown = (raw) => {
    if (raw == null || raw === "") return "";

    if (!ready()) {
      console.warn("chat-markdown: markdown dependencies not ready", {
        marked: typeof window.marked,
        markedParse: typeof window.marked?.parse,
        hljs: typeof window.hljs,
        highlightElement: typeof window.hljs?.highlightElement,
        DOMPurify: typeof window.DOMPurify,
        sanitize: typeof window.DOMPurify?.sanitize,
      });

      return fallback(raw);
    }

    try {
      const parse = getMarkedParse();

      const html = parse(
        String(raw).replace(/^[\u200B\u200C\u200D\u200E\u200F\uFEFF]/, ""),
        { gfm: true, breaks: true }
      );

      const clean = sanitize(html);
      const highlighted = highlightAll(clean);

      // Keep DOMPurify as the final security boundary.
      return sanitize(highlighted);
    } catch (err) {
      console.warn("chat-markdown: parse failed, using fallback", err);
      return fallback(raw);
    }
  };
})();

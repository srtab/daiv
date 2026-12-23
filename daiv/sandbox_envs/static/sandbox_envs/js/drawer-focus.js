/**
 * Keyboard focus for the side drawers of this app: the environment drawer and the paste overlay nested in it.
 */
(function () {
    const FOCUSABLE = "a[href], button, input, select, textarea, [tabindex]:not([tabindex='-1'])";

    const shown = (el) => el.getClientRects().length > 0;

    window.drawerFocus = {
        /** Focus `el` once `x-show` has revealed it, which takes a frame or two. */
        whenShown(el, tries = 10) {
            if (!el) return;
            el.focus({preventScroll: true});
            if (document.activeElement !== el && tries > 0) {
                requestAnimationFrame(() => this.whenShown(el, tries - 1));
            }
        },

        /** Keep Tab inside `panel`, bringing focus back when it was left outside. */
        trapTab(event, panel) {
            const stops = [...panel.querySelectorAll(FOCUSABLE)].filter((el) => !el.disabled && shown(el));
            if (!stops.length) return;
            const active = document.activeElement;
            const edge = event.shiftKey ? stops[0] : stops.at(-1);
            const inside = panel.contains(active) && !(event.shiftKey && active === panel);
            if (inside && active !== edge) return;
            event.preventDefault();
            (event.shiftKey ? stops.at(-1) : stops[0]).focus();
        },

        /** The open drawer nested in `panel`, or `panel` itself. */
        topLayer(panel) {
            return [...panel.querySelectorAll("[aria-modal='true']")].find(shown) ?? panel;
        },
    };
})();

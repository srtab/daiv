"""Repository-wide guards on motion: how the stylesheet's animations fill, and where timings come from.

Lives at the top of tests/unit_tests/ rather than mirroring an app package: there is one
stylesheet, and the rules below hold for all of it and for every template.

An animation that fills forwards keeps its properties under animation control after it
ends, and `transform` then resolves to a matrix — an *identity* matrix for a keyframe set
with only a `from` step, but a matrix either way. Identity is still a transform, so the
element stays a containing block for `position: fixed` descendants, which pinned every
picker bottom sheet to the bottom of its animated card instead of the bottom of the
viewport. Animations that move a transform therefore fill `backwards`: the delay is still
covered, and the transform is released the moment the animation ends.
"""

from __future__ import annotations

import re

from tests.unit_tests.test_surface_contrast import iter_rules
from tests.unit_tests.test_template_comments import DAIV_DIR, iter_template_files

INPUT_CSS = DAIV_DIR / "static_src" / "css" / "input.css"

# Keyframe blocks nest exactly one level (the steps), so the inner alternation is enough.
KEYFRAMES = re.compile(r"@keyframes\s+([\w-]+)\s*\{((?:[^{}]|\{[^{}]*\})*)\}")
ANIMATION = re.compile(r"animation:\s*([^;]+);")

# The individual transform properties establish a containing block on the same terms.
CONTAINING_BLOCK_PROPERTIES = ("transform", "translate", "rotate", "scale", "perspective")
TRANSFORM = re.compile(r"\b({})\s*:".format("|".join(CONTAINING_BLOCK_PROPERTIES)))

FORWARD_FILL = {"both", "forwards"}

TIMING = re.compile(r"(?<![\w-])(?:transition|animation)(?:-duration|-delay)?:\s*([^;\"]+)")
LITERAL_TIME = re.compile(r"(?<![\w.-])(?:\d*\.)?\d+m?s\b")
FOREIGN_TIMING = re.compile(
    r"(?<![\w-])(?:(?:duration|delay)-\d+|transition-all|animate-(?:pulse|spin|ping|bounce)"
    r"|x-transition(?:\.[\w.]+)?(?=[\s>]))"
)
BACKDROP = re.compile(r"<div\s[^>]*class=\"(?:drawer|sheet)-backdrop\"[^>]*>")


def _literal_times(source: str) -> list[str]:
    """Declarations that write a time out; a `var()` fallback, as the toast's lifetime has, is not one."""
    return [
        declared.group(0)
        for declared in TIMING.finditer(source)
        if LITERAL_TIME.search(re.sub(r"var\([^()]*\)", "", declared.group(1)))
    ]


def test_transform_animations_never_fill_forwards():
    source = INPUT_CSS.read_text(encoding="utf-8")
    moves_transform = {name for name, steps in KEYFRAMES.findall(source) if TRANSFORM.search(steps)}

    assert moves_transform, "expected the stylesheet to still carry transform keyframes"

    offenders = [
        shorthand.strip()
        for shorthand in ANIMATION.findall(source)
        if (parts := set(shorthand.split())) & moves_transform and parts & FORWARD_FILL
    ]

    assert not offenders, (
        "A forward fill leaves a transform behind, which makes the element a containing "
        "block for `position: fixed` children. Use `backwards`:\n" + "\n".join(offenders)
    )


def test_an_element_animating_transform_does_not_also_position_with_it():
    """A keyframe without a `to` step animates towards the element's own `transform`, so a rule that
    centres with `transform: translateX(-50%)` and runs `fade-up` starts off-centre and slides in
    diagonally. Position with the individual `translate` property instead."""
    source = INPUT_CSS.read_text(encoding="utf-8")
    moves_transform = {name for name, steps in KEYFRAMES.findall(source) if TRANSFORM.search(steps)}
    offenders = [
        selector
        for selector, body in iter_rules(INPUT_CSS)
        if (shorthand := ANIMATION.search(body))
        and set(shorthand.group(1).replace(",", " ").split()) & moves_transform
        and re.search(r"(?<![\w-])transform\s*:", body)
    ]

    assert not offenders, "transform both animated and used for layout:\n" + "\n".join(offenders)


def test_every_element_fading_out_through_display_keeps_its_transitions_under_reduced_motion():
    """The reduced-motion whitelist replaces `transition-property`, which re-pairs each element's
    `allow-discrete` by index, so an element that fades out through `display` must be exempt."""
    rules = list(iter_rules(INPUT_CSS))
    exempt = next(
        re.findall(r"\.[\w-]+|\[[\w-]+\]", selector.split(")")[0])
        for selector, body in rules
        if selector.startswith(":not(") and "transition-property" in body
    )
    offenders = [
        part
        for selector, body in rules
        if "allow-discrete" in body
        for part in selector.split(", ")
        if "::backdrop" not in part and not any(hook in part for hook in exempt)
    ]

    assert not offenders, "fades out through `display` but isn't exempt from the whitelist:\n" + "\n".join(offenders)


def test_literal_times_sees_past_tokens_and_fallbacks():
    assert _literal_times("transition: color 0.15s ease; animation: x var(--motion-loop) linear;") == [
        "transition: color 0.15s ease"
    ]
    assert _literal_times("animation: toast-timer var(--toast-ttl, 5s) linear forwards;") == []
    assert _literal_times('style="animation-delay: 80ms"') == ["animation-delay: 80ms"]


def test_every_duration_is_a_motion_token():
    """A written-out time drifts from the tokens one rule at a time, and Tailwind's stock loops and Alpine's
    `x-transition` modifiers bring timings of their own."""
    offenders = []
    for path in [INPUT_CSS, *(path for path in iter_template_files() if path.suffix == ".html")]:
        source = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.DOTALL)
        found = _literal_times(source) + FOREIGN_TIMING.findall(source)
        offenders += [f"{path.relative_to(DAIV_DIR)}: {match}" for match in found]

    assert not offenders, "use the motion tokens (DESIGN.md, Motion):\n" + "\n".join(offenders)


def test_every_backdrop_fades_with_its_panel():
    tags = [
        (path, tag)
        for path in iter_template_files()
        if path.suffix == ".html"
        for tag in BACKDROP.findall(path.read_text(encoding="utf-8"))
    ]
    offenders = [
        f"{path.relative_to(DAIV_DIR)}: {tag}"
        for path, tag in tags
        if ('data-fades="slow"' if "drawer-backdrop" in tag else "data-fades") not in tag
    ]

    assert tags, "expected the templates to still carry backdrops"
    assert not offenders, "backdrops that hard-cut or run out of step:\n" + "\n".join(offenders)


def test_the_homepage_reveals_only_its_hero():
    """An entrance further down plays on load, before anyone has scrolled to it."""
    source = (DAIV_DIR / "dashboard/templates/dashboard/homepage.html").read_text(encoding="utf-8")
    hero, _, below = source.partition("</section>")

    assert "animate-fade-up" in hero
    assert "animate-fade-up" not in below

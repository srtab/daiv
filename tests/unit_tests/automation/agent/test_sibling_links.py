from unittest.mock import Mock

from automation.agent.sibling_links import (
    RELATED_END,
    RELATED_START,
    RelatedMergeRequest,
    aensure_related_links,
    render_related_block,
    with_related_block,
)
from codebase.base import GitPlatform, MergeRequest, User
from tests.unit_tests.translation_stub import catalog, shipped


def rel(
    slug: str,
    *,
    title: str = "T",
    url: str = "u",
    description: str = "body",
    iid: int = 1,
    platform: GitPlatform = GitPlatform.GITLAB,
) -> RelatedMergeRequest:
    merge_request = MergeRequest(
        repo_id=slug,
        merge_request_id=iid,
        source_branch="feat",
        target_branch="main",
        title=title,
        description=description,
        author=User(id=1, username="daiv"),
        draft=False,
        web_url=url,
    )
    client = Mock(git_platform=platform)
    client.get_merge_request.return_value = merge_request
    return RelatedMergeRequest(client=client, repo_slug=slug, merge_request=merge_request)


def test_render_related_block():
    assert render_related_block(rel("g/app"), [rel("g/mod", iid=3)]) == (
        f"{RELATED_START}\n**Related merge requests** (same DAIV session):\n\n- g/mod!3\n{RELATED_END}"
    )


def test_render_related_block_uses_github_references_on_github():
    assert "- octo/mod#3" in render_related_block(rel("g/app"), [rel("octo/mod", iid=3, platform=GitPlatform.GITHUB)])


def test_render_related_block_writes_no_title_or_url():
    """A platform reference is resolved per reader; a title or URL written out reaches readers of this repository
    who can't see the other one."""
    block = render_related_block(
        rel("g/app"), [rel("g/secret", title="Rotate prod KMS keys", url="https://gl/g/secret/-/mr/3")]
    )

    assert "Rotate prod KMS keys" not in block
    assert "https://gl/g/secret" not in block


def test_with_related_block_replaces_existing_block_once():
    old = f"intro\n\n{RELATED_START}\nold\n{RELATED_END}\n\noutro"
    new = f"{RELATED_START}\nnew \\1\n{RELATED_END}"

    assert with_related_block(old, new) == f"intro\n\n{new}\n\noutro"


def test_with_related_block_appends_when_absent():
    block = f"{RELATED_START}\nx\n{RELATED_END}"

    assert with_related_block("body\n", block) == f"body\n\n{block}"
    assert with_related_block("", block) == block


async def test_ensure_updates_each_mr_with_the_others():
    first, second = rel("g/app", title="A", url="ua", iid=1), rel("g/mod", title="B", url="ub", iid=2)

    await aensure_related_links([first, second])

    first.client.update_merge_request.assert_called_once_with(
        "g/app", 1, description=with_related_block("body", render_related_block(rel("g/app"), [second]))
    )
    second.client.update_merge_request.assert_called_once_with(
        "g/mod", 2, description=with_related_block("body", render_related_block(rel("g/app"), [first]))
    )


async def test_ensure_skips_unchanged_descriptions():
    other = rel("g/mod", iid=2)
    current = rel("g/app", description=with_related_block("body", render_related_block(rel("g/app"), [other])))

    await aensure_related_links([current, other])

    current.client.update_merge_request.assert_not_called()
    other.client.update_merge_request.assert_called_once()


async def test_ensure_noop_below_two():
    only = rel("g/app")

    await aensure_related_links([only])
    await aensure_related_links([])

    only.client.update_merge_request.assert_not_called()


async def test_ensure_survives_one_failed_update(caplog):
    first, second = rel("g/app", iid=1), rel("g/mod", iid=2)
    first.client.update_merge_request.side_effect = RuntimeError("boom")

    await aensure_related_links([first, second])

    second.client.update_merge_request.assert_called_once()
    assert "Could not link g/app" in caplog.text


async def test_ensure_builds_the_update_from_the_current_remote_description():
    first, second = rel("g/app", description="stale", iid=1), rel("g/mod", iid=2)
    first.client.get_merge_request.return_value = first.merge_request.model_copy(
        update={"description": "edited by a reviewer"}
    )

    await aensure_related_links([first, second])

    first.client.update_merge_request.assert_called_once_with(
        "g/app", 1, description=with_related_block("edited by a reviewer", render_related_block(rel("g/app"), [second]))
    )


async def test_ensure_skips_when_the_current_description_already_has_the_block():
    other = rel("g/mod", iid=2)
    current = rel("g/app", description="stale")
    current.client.get_merge_request.return_value = current.merge_request.model_copy(
        update={"description": with_related_block("body", render_related_block(rel("g/app"), [other]))}
    )

    await aensure_related_links([current, other])

    current.client.update_merge_request.assert_not_called()


async def test_ensure_survives_one_failed_read(caplog):
    first, second = rel("g/app", iid=1), rel("g/mod", iid=2)
    first.client.get_merge_request.side_effect = RuntimeError("boom")

    await aensure_related_links([first, second])

    first.client.update_merge_request.assert_not_called()
    second.client.update_merge_request.assert_called_once()
    assert "Could not link g/app" in caplog.text


def _rel_in(slug: str, iid: int, parent: str = "") -> RelatedMergeRequest:
    entry = rel(slug, iid=iid)
    return RelatedMergeRequest(entry.client, entry.repo_slug, entry.merge_request, parent_repo_id=parent)


def test_each_merge_request_sees_its_submodules_to_merge_first_and_what_records_it():
    app, lib, inner, other = (
        _rel_in("g/app", 1),
        _rel_in("g/lib", 2, "g/app"),
        _rel_in("g/inner", 3, "g/lib"),
        _rel_in("g/other", 4),
    )
    everyone = [app, lib, inner, other]

    def block(viewer):
        return render_related_block(viewer, [e for e in everyone if e is not viewer])

    assert block(app) == (
        f"{RELATED_START}\n**Merge first** (submodules this merge request points at):\n\n- g/lib!2\n\n"
        f"**Related merge requests** (same DAIV session):\n\n- g/inner!3\n- g/other!4\n{RELATED_END}"
    )
    middle = block(lib)
    assert "**Merge first** (submodules this merge request points at):\n\n- g/inner!3" in middle
    assert "**Recorded by**:\n\n- g/app!1" in middle
    assert "- g/other!4" in middle
    assert block(inner).startswith(f"{RELATED_START}\n**Recorded by**:\n\n- g/lib!2\n")


def test_rerendering_replaces_the_block_instead_of_adding_one():
    app, lib = _rel_in("g/app", 1), _rel_in("g/lib", 2, "g/app")
    once = with_related_block("body", render_related_block(app, [lib]))

    assert with_related_block(once, render_related_block(app, [lib])) == once
    assert once.count(RELATED_START) == 1


def test_the_related_heading_is_in_the_instance_default(platform, portuguese_default):
    entries = shipped("automation")

    with catalog(entries, code="pt"):
        block = render_related_block(rel("g/app", platform=platform), [rel("g/mod", iid=3, platform=platform)])

    noun = "merge requests" if platform == GitPlatform.GITLAB else "pull requests"
    assert entries[f"**Related {noun}** (same DAIV session):"] in block

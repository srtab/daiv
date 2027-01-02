import pytest
from sessions.starter_tasks import StarterTask

from codebase.base import GitPlatform
from codebase.conf import settings as codebase_settings

ROWS = [{"name": "code-review"}, {"name": "help"}, {"name": "plan"}]


def test_the_four_tasks_and_where_each_leaves_the_cursor():
    tasks = [(task.label, task.before_cursor, task.after_cursor) for task in StarterTask.offered(ROWS)]

    assert tasks == [
        ("Explain this repository", "Explain how this repository is structured and where to start reading.", ""),
        ("Plan a change", "/plan ", ""),
        ("Fix a bug", "Fix this bug.\n\nWhat happens: ", "\nWhat should happen: "),
        ("Review a merge request", "/code-review ", ""),
    ]


def test_github_reviews_a_pull_request(mocker):
    mocker.patch.object(codebase_settings, "CLIENT", GitPlatform.GITHUB)

    assert StarterTask.offered(ROWS)[-1].label == "Review a pull request"


@pytest.mark.parametrize(
    ("missing", "labels"),
    [
        ("code-review", ["Explain this repository", "Plan a change", "Fix a bug"]),
        ("plan", ["Explain this repository", "Fix a bug", "Review a merge request"]),
    ],
)
def test_a_task_whose_command_does_not_load_is_left_out(missing, labels):
    rows = [row for row in ROWS if row["name"] != missing]

    assert [task.label for task in StarterTask.offered(rows)] == labels

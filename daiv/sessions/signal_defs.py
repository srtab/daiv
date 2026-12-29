"""Signals that ``sessions`` sends. No project imports here, so any module can import this at the top.

The receivers live in ``sessions.signals``, ``memory.signals`` and ``notifications.signals``.
"""

from django.dispatch import Signal

# Sent (``asend_robust``) by ``execute_run`` once a run's checkout is ready and its ``on_context_ready`` hook passed.
# Arguments: run_id (str), loads_review (bool, whether a shared ``code-review`` loads in it).
run_started = Signal()

# Emitted by ``RunManager.finish``/``afinish`` when a non-chat Run reaches a terminal status. Arguments: run (Run),
# skip_dispatch (bool, the sender releases the next run itself), never_started (bool, failed before it started).
run_finished = Signal()

# Emitted by ``RunManager.finish``/``afinish`` for every Run that reaches a terminal status, chat included, before
# ``run_finished``. Arguments: run (Run) and ``run_finished``'s flags.
run_ended = Signal()

# Emitted when CI fails on a commit DAIV pushed and the merge request's CI attempts are spent; once per commit.
# Arguments: ownership (MergeRequestOwnership), session (Session, the owning one), failing_jobs (list[str]),
# pipeline_url (str), sha (str).
watch_exhausted = Signal()

# Emitted when the consecutive-run limit turns a CI or delegation wake into a remembered event. Arguments: session
# (Session), first_blocked_event_id (str, the first event the current streak blocked), runs_in_a_row (int).
inbox_paused = Signal()

# Sent (``send_robust``) when a person opens a session's page. Arguments: session (Session), user (User).
session_viewed = Signal()

# Sent (``send_robust``) when a person opens the sessions list filtered to one batch. Arguments: batch_id
# (uuid.UUID), user (User).
batch_viewed = Signal()

# Sent (``asend_robust``) by admission when it refuses a service account's job for its unusable default model.
# Arguments: account (User, its failure streak open), model (str, the default model).
default_model_refused = Signal()

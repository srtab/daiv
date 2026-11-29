"""A session's inbox: everything that asks an existing session to act, and how it reaches the agent.

A CI result, a mention on a merge request the session owns, a chat message sent while it is busy, a follow-up job,
a delegated batch finishing: each becomes an ``InboxEvent`` on that session, posted through
:meth:`sessions.inbox.post.Inbox.apost`, the only way in but for a coordinator's leg follow-up, which
:meth:`sessions.inbox.leg_follow_ups.LegFollowUps.post` posts together with its run. The rules:

- **An event wakes the agent or is only remembered.** ``wake`` is fixed when the event is posted. A remembered event
  starts no run; the next run on its branch takes it as context. Only CI and delegation events can be turned into
  remembered ones at take time, by the consecutive-run limit (:mod:`sessions.inbox.policy`), so a person's
  request is never dropped.
- **One run per session, claimed when the run is created.** :meth:`sessions.inbox.drain.Drain.astart` claims
  ``Session.active_run_id`` with the run's pk in the same transaction that makes the run READY, and ``run_job_task``
  runs it under the ``Claimed`` lock policy: it heartbeats and releases, and never polls. Until a worker starts it, a
  per-minute task on the interactive queue heartbeats the claim, and a run that ends without its task running frees it
  when it ends. No worker waits for a busy session; the drain is retried when the holder's run ends, and by the sweep.
- **A run serves one requester and acts as them** (:class:`sessions.inbox.requester.Requester`): the DAIV user whose
  request woke it, else a person's platform account no one linked (acting as no one), else, for what DAIV woke on its
  own, the user who delegated a finished batch or the session's owner; ``run_job_task`` takes that user from the run,
  never from the session. Requests from different people get runs of their own. A platform account is known only as
  the active DAIV user who signed in with it, never one that only shares its username or email.
- **One QUEUED next run per busy session, branch and requester.** A waking event that lands on a busy session joins
  its requester's QUEUED run for the event's branch, or creates it, so every source gets a ``Run`` id to show or
  return while it waits. The drain promotes it to READY when the slot frees.
- **A run takes the pending events for its branch and requester.** The branch and requester are those of the oldest
  waking event. Every waking event of that requester whose ``ref`` is blank or equals the branch is taken, and every
  remembered one for the branch, up to the first builtin slash command; the rest wait for runs of their own. A command
  runs alone, as the slash-command middleware answers it only as a run's whole request. A chat message, a follow-up
  job sent without a branch and a finished batch follow the session to the branch its runs moved to; a mention or a
  CI result keeps its merge request's. Of the pending events sharing a ``subject`` only the newest is taken; the older
  ones become ``superseded``.
- **An event about another repository of a multi-repository session names it** (``InboxEvent.repo_id``, blank for the
  session's own). Its ``ref`` and merge request are that repository's, it waits for the session's next run on the
  session's branch, as a chat message does, and a subject is only shared by events about the same repository. A CI
  attempt is spent and an answer posted on that repository's merge request.
- **Remembered events reach the model as a hidden synthetic message.** :meth:`sessions.inbox.render.RunInput.render`
  turns the taken events into a ``synthetic_message(kind="inbox")`` the transcript hides, followed by one
  ``HumanMessage`` with people's words, or a DAIV-written prompt when only CI or a delegation woke the run.
- **The run's end settles its events** (:mod:`sessions.inbox.complete`): handled when it succeeds or asks a question,
  dismissed when its owner stopped it, retried up to three times when it fails, then failed. Then the next drain runs.
  A chat message, a mention or a delegation result is retried only when its run failed before its agent got it, as the
  agent may have acted on it; a CI failure is retried either way. A job is not retried once the drain handed its run
  to a worker, as its caller follows that run: a follow-up job fails with it, as a merge request job and a leg
  follow-up do.
- **A leg follow-up** (:mod:`sessions.inbox.leg_follow_ups`) has its own run from the moment it is posted, runs alone
  with the branch's remembered events, is never retried, and stops at its start when its leg's merge request was merged
  or closed. It always wakes the leg, but its run counts toward the leg's streak of runs DAIV started itself.

A chat message sent while the session is busy runs as a task-backed ``chat`` run the drain starts. The chat-specific
paths tell such a run from an inline turn by whether it has a ``task_result``, not by its trigger type:
``sync_stuck_runs`` re-syncs it from its task instead of reaping it as an orphaned turn, ``finalize_chat_run`` is never
called for it, and the chat cancel endpoint stops it through ``RunManager.cancel``. An inline turn takes the session's
pending remembered events when it claims the slot, as context; waking events wait for the drain.
"""

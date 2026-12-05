from django.dispatch import Signal

# Emitted on commit once a failed dispatch has been recorded on the scheduled job.
# Arguments: schedule_pk (int).
schedule_dispatch_failed = Signal()

# Sent (``send_robust``) when a person opens a schedule's page. Arguments: schedule (ScheduledJob), user (User).
schedule_viewed = Signal()

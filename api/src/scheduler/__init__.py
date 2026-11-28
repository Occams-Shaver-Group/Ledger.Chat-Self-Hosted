"""Background work that is not tied to a request.

Only one job exists today: running scheduled reports (review finding 30).
"""

from src.scheduler.mailer import (
    MailerNotConfiguredError,
    mailer_configured,
    send_email,
)
from src.scheduler.service import SchedulerService, next_run_after, period_for

__all__ = [
    "MailerNotConfiguredError",
    "SchedulerService",
    "mailer_configured",
    "next_run_after",
    "period_for",
    "send_email",
]

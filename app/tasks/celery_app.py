"""Celery application — background-job seam.

Run a worker:
    celery -A app.tasks.celery_app worker --loglevel=INFO --concurrency=4
Run the periodic poller (beat):
    celery -A app.tasks.celery_app beat --loglevel=INFO

Concurrency is the point: beat queues one `process_message` task per email, so
four resumes arriving together are extracted in parallel instead of one after
another. `--pool=solo` runs a single task at a time and undoes that — use it
only for debugging. On Windows, where prefork is unsupported, use
`--pool=threads --concurrency=4`; the work is I/O-bound (Gmail, OCR, the LLM),
so threads lose almost nothing.
"""
from __future__ import annotations

from celery import Celery
from celery.signals import worker_process_shutdown, worker_shutdown

from app.config import settings


@worker_process_shutdown.connect
@worker_shutdown.connect
def _logout_of_mailboxes(**_kwargs) -> None:
    """End every mail session this process holds before it exits.

    Each prefork child keeps its own logged-in IMAP connections and SMTP
    session. A child that just dies leaves those sessions counted against the
    account until Zoho times them out, and a restart with four children and
    two mailboxes orphans eight at once. A LOGOUT ends them immediately.
    """
    from app.email_client.factory import close_email_clients

    close_email_clients()


def _mail_poll_schedule() -> dict:
    """Always empty: beat never polls the mailboxes.

    The API process owns the 24/7 mail poll (`app/ingestion/autopoll.py`) and
    runs it whether or not a worker is up. A beat entry as well would put two
    schedulers over the same mail, and the pm2 deployment does not run beat at
    all — which is how a worker being online used to mean nothing polled. Kept
    as a function so the schedule below still documents where the poll went.
    """
    return {}


celery_app = Celery(
    "resume_ingest",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
    include=["app.tasks.jobs", "app.tasks.reconciler", "app.tasks.sla_checker", "app.inbox.tasks"],
)

celery_app.conf.update(
    imports=["app.tasks.jobs", "app.tasks.reconciler", "app.tasks.sla_checker", "app.inbox.tasks"],
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_track_started=True,
    # The API probes for a live worker inside a request, so a down broker has
    # to fail in seconds rather than hang on the default connect timeout.
    broker_transport_options={"socket_connect_timeout": 3, "socket_timeout": 3},
    result_backend_transport_options={"socket_connect_timeout": 3, "socket_timeout": 3},
    # The reconciler sweep. Every OCR job the pipeline could not wait out is
    # sitting on an ingestion row with its job id; this is what goes back for
    # the answer. It is single-flighted on a Redis lock, so a tick landing on
    # top of a slow sweep is a no-op rather than a double submission.
    beat_schedule={
        # Draining the mailboxes is *not* scheduled here — the API process
        # owns that poll, 24/7 (`app/ingestion/autopoll.py`). The schedule
        # below is only the housekeeping that has to happen whether or not
        # anyone is looking.
        **_mail_poll_schedule(),
        "reconcile-ocr-jobs": {
            "task": "app.tasks.reconciler.reconcile_ocr_jobs",
            "schedule": float(settings.reconciler_interval_seconds),
        },
        # The SLA sweep. It had a task wrapper and no schedule, which meant a
        # profile nobody had touched was only ever found when an admin went
        # looking for profiles nobody had touched — the one case the alert was
        # supposed to cover on its own.
        #
        # `scan` is idempotent by construction: a breach already recorded as
        # active is not re-recorded and not re-announced, and one that has been
        # dealt with closes itself. So a tick landing on top of a slow sweep
        # costs a duplicate query and nothing else.
        # The auto-reply catch-up. Ingestion hands each reply to a background
        # sender and returns; this is what notices when one of those never went
        # out. Idempotent by construction — `auto_reply_sent` is written only
        # after a send returns, so a sweep landing on a quiet queue is a query
        # and nothing else.
        "flush-auto-replies": {
            "task": "app.tasks.jobs.flush_auto_replies",
            "schedule": float(settings.auto_reply_sweep_interval_seconds),
        },
        # Leave cover: lend today's leave-takers' pending work to their cover,
        # and hand back whatever is still pending once the day is over.
        "leave-cover-sweep": {
            "task": "app.tasks.jobs.leave_cover_sweep",
            "schedule": 900.0,
        },
        "scan-sla-breaches": {
            "task": "app.tasks.sla_checker.scan_sla_breaches",
            "schedule": float(settings.sla_scan_interval_seconds),
        },
        # The WhatsApp inbox's catch-up: webhooks stored but never finished,
        # and files Meta would not hand over the first time. An event is
        # claimed before it is touched, so a tick landing on a busy one skips it.
        "sweep-whatsapp-inbox": {
            "task": "app.inbox.tasks.sweep_inbox",
            "schedule": 60.0,
        },
    },
)



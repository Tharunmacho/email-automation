"""The inbox's Celery tasks, for deployments that run a worker.

`process_inbox_event` is what the webhook queues. `sweep_inbox` runs on beat
and picks up whatever was left behind: an event queued to a worker that died,
a file whose download failed. Both are safe to run twice (see `events.py`).
"""
from __future__ import annotations

from app.inbox import events
from app.tasks.celery_app import celery_app


@celery_app.task(name="app.inbox.tasks.process_inbox_event")
def process_inbox_event(event_id: str) -> bool:
    done = events.process_event(event_id)
    events.fetch_pending_media()
    return done


@celery_app.task(name="app.inbox.tasks.sweep_inbox")
def sweep_inbox() -> dict:
    return events.sweep()

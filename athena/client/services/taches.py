"""Cloud Tasks enqueue — the portal's signal channel to ``/taches/portail/evenement``.

IAM restricts the portal to task creation only; handler idempotence handles
duplicates, and the main service's reconciliation cron replays missed envelopes.
"""

import json
import logging
import os
from datetime import datetime, timezone
from functools import lru_cache

from client.config import PORTAIL_QUEUE, TASKS_LOCATION

from utils.logging_setup import log_portail_event

logger = logging.getLogger(__name__)

EVENEMENTS = (
    "ouverte",
    "soumise",
    "renvoi",
    "rdv_demande",
    "rdv_retenir",
    "rdv_reserver",
    "rdv_reporter",
    "rdv_annuler",
)


@lru_cache(maxsize=1)
def _client():
    from google.cloud import tasks_v2

    return tasks_v2.CloudTasksClient()


def signaler(event: str, invitation_id: str, batch: str | None = None) -> None:
    """Enqueue a portal event; raises on enqueue failure (non-fatal at finalization)."""
    if event not in EVENEMENTS:
        raise ValueError(f"unknown portail event: {event}")
    from google.cloud import tasks_v2

    corps = {
        "event": event,
        "invitation_id": invitation_id,
        "batch": batch,
        "emis_at": datetime.now(timezone.utc).isoformat(),
    }
    client = _client()
    parent = client.queue_path(
        os.environ["FIREBASE_PROJECT_ID"], TASKS_LOCATION, PORTAIL_QUEUE
    )
    client.create_task(
        request={
            "parent": parent,
            "task": {
                "app_engine_http_request": {
                    "http_method": tasks_v2.HttpMethod.POST,
                    "relative_uri": "/taches/portail/evenement",
                    "app_engine_routing": {"service": "default"},
                    "headers": {"Content-Type": "application/json"},
                    "body": json.dumps(corps).encode(),
                }
            },
        }
    )
    log_portail_event(
        "tache_enfilee", invitation_id=invitation_id, batch=batch, evenement=event
    )

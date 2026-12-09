"""Outbound email via Microsoft Graph sendMail (portail client).

One function, one responsibility. ``saveToSentItems: true`` keeps a copy of
every invitation and accusé in the juriste's « Éléments envoyés » folder —
the natural evidentiary trail. Failures raise (GraphError); retry semantics
belong to the caller (Cloud Tasks for the accusé path, the UI for emission).
"""

from typing import Optional

from config import Config
from utils import graph


def envoyer(
    destinataire: str,
    objet: str,
    corps_html: str,
    *,
    expediteur_nom: Optional[str] = None,
) -> None:
    """Send an HTML email from the configured sender mailbox.

    Raises GraphNotConfigured when GRAPH_* is absent and GraphError on HTTP failure.
    *expediteur_nom* is passed by request-context callers so this module stays
    pure (never importing ``models``); ``None`` falls back to ``Config``.

    Sender mailbox (``GRAPH_SENDER_UPN``) is fixed due to Exchange RBAC scope;
    making it editable requires keying ``utils/graph``'s token cache on the
    credential triple so workers do not reuse old-tenant tokens.
    """
    # « from » explicite = Send As sur alias sans permission additionnelle ;
    # « name » omis si non configuré pour préserver la forme par défaut.
    nom = Config.GRAPH_SENDER_NAME if expediteur_nom is None else expediteur_nom
    expediteur: dict = {"address": Config.GRAPH_SENDER_UPN}
    if nom:
        expediteur["name"] = nom
    graph.graph_post(
        f"/users/{Config.GRAPH_SENDER_UPN}/sendMail",
        {
            "message": {
                "subject": objet,
                "body": {"contentType": "HTML", "content": corps_html},
                "from": {"emailAddress": expediteur},
                "toRecipients": [{"emailAddress": {"address": destinataire}}],
            },
            # Copie dans les « Éléments envoyés » de la boîte (trace probante).
            "saveToSentItems": True,
        },
    )

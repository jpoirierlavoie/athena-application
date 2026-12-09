"""Client portal package (second App Engine service « portail »).

Isolation by construction: ``client.wsgi:app`` registers only ``portail_bp``
and never imports ``models``, ``security``, or ``config`` from the main service
(avoids constructing the default-DB client or resolving main-service secrets).
"""

from flask import Blueprint, request
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

portail_bp = Blueprint("portail", __name__)


def _client_ip() -> str:
    # CF-Connecting-IP is trustworthy only behind the Cloudflare + App Engine firewall.
    cf_ip = request.headers.get("CF-Connecting-IP", "").strip()
    if cf_ip:
        return cf_ip.split(",")[0].strip()
    return get_remote_address()


# Rate-limits /session and /api/renvoi (in-memory per instance).
limiter = Limiter(
    key_func=_client_ip,
    default_limits=[],
    storage_uri="memory://",
)

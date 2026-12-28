"""MCP layer: embedded OAuth 2.1 server (``oauth_bp``) and stateless Streamable HTTP endpoint (``mcp_bp``).

Capabilities derive from :mod:`mcp.disclosure`; writes run via :mod:`mcp.write_support`.
DAV-exposed writes must bump CTags (``bump_ctag(collection_for(dossier_id))`` or ``services/carnet.apres_ecriture_contact``) so DavX5 re-syncs.
"""

from flask import Blueprint

from config import Config

# RFC 8707 canonical resource URI (from configured origin, never request.host).
MCP_RESOURCE: str = f"{Config.MCP_CANONICAL_ORIGIN}/mcp"

# Hard allowlist of OAuth redirect URIs (localhost also allowed outside prod).
ALLOWED_REDIRECT_URIS: frozenset[str] = frozenset(
    {
        "https://claude.ai/api/mcp/auth_callback",
        "https://claude.com/api/mcp/auth_callback",
    }
)

# MCP protocol revisions supported, newest first.
SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = (
    "2026-07-28",
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
)
# Sessionless per-request _meta and Mcp-Method/Mcp-Name replace initialize here.
FIRST_MODERN_PROTOCOL_VERSION: str = "2026-07-28"
# Absent MCP-Protocol-Version header defaults to 2025-03-26 per spec.
DEFAULT_PROTOCOL_VERSION: str = "2025-03-26"

SCOPE_READ: str = "athena:read"
# Granted only from the French consent checkbox, never requested scope alone.
SCOPE_WRITE: str = "athena:write"
# Advertised in RFC 8414 / RFC 9728 metadata; non-read scopes gate writes.
SCOPES_SUPPORTED: tuple[str, ...] = (SCOPE_READ, SCOPE_WRITE)

# Token / code lifetimes (seconds).
ACCESS_TOKEN_TTL: int = 3600
REFRESH_TOKEN_TTL: int = 30 * 86400
AUTH_CODE_TTL: int = 300

# Origins allowed to send an Origin header to /mcp (DNS-rebinding defense).
ALLOWED_BROWSER_ORIGINS: frozenset[str] = frozenset(
    {
        "https://claude.ai",
        "https://claude.com",
        Config.MCP_CANONICAL_ORIGIN,
    }
)

# ── Blueprints ──────────────────────────────────────────────────────────

mcp_bp = Blueprint("mcp", __name__)
oauth_bp = Blueprint("mcp_oauth", __name__)


def register_mcp(app) -> None:
    """Attach routes and register both MCP blueprints on *app*.

    CSRF exemptions: the /mcp endpoint and the machine-facing OAuth
    endpoints (/oauth/register, /oauth/token, /oauth/revoke) are exempted
    at the view level in their modules; the /oauth/authorize POST (the one
    browser-origin form in the flow) keeps CSRF enforcement.
    """
    # Import for side effects: the modules attach their routes to the
    # blueprints defined above.
    from mcp import endpoint, oauth  # noqa: F401

    app.register_blueprint(oauth_bp)
    app.register_blueprint(mcp_bp)


__all__ = [
    "ACCESS_TOKEN_TTL",
    "ALLOWED_BROWSER_ORIGINS",
    "ALLOWED_REDIRECT_URIS",
    "AUTH_CODE_TTL",
    "DEFAULT_PROTOCOL_VERSION",
    "FIRST_MODERN_PROTOCOL_VERSION",
    "MCP_RESOURCE",
    "REFRESH_TOKEN_TTL",
    "SCOPES_SUPPORTED",
    "SCOPE_READ",
    "SCOPE_WRITE",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "mcp_bp",
    "oauth_bp",
    "register_mcp",
]

"""WSGI entrypoint for the « portail » App Engine service (registers only portal routes)."""

from client.app import create_portail_app

app = create_portail_app()

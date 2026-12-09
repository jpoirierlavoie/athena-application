"""Subprocess prelude isolating real-app probes: keeps Firestore mocked and blocks/reports
credential lookups, outbound gRPC channels, and non-local network calls."""

import ipaddress
import json
import os
import socket
import subprocess
import sys
import textwrap

ATHENA = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

GUARD_MARKER = "@@CHILD_GUARD@@"

_STRIPPED_ENV = ("FIRESTORE_EMULATOR_HOST",)

# Strip gRPC proxy vars and force NO_PROXY=* so guards inspect real target hosts.
NO_PROXY = {"NO_PROXY": "*", "no_proxy": "*"}
PROXY_VARIABLES = frozenset({"http_proxy", "https_proxy", "all_proxy",
                             "grpc_proxy"})


def without_proxies(env) -> dict:
    """Return env without proxy variables and with NO_PROXY=*."""
    kept = {key: value for key, value in env.items()
            if key.lower() not in PROXY_VARIABLES}
    kept.update(NO_PROXY)
    return kept

# grpc.experimental.aio holds its own references to grpc.aio factories.
CHANNEL_FACTORIES = (
    ("google.api_core.grpc_helpers", "create_channel"),
    ("google.api_core.grpc_helpers_async", "create_channel"),
    ("grpc", "secure_channel"),
    ("grpc", "insecure_channel"),
    ("grpc.aio", "secure_channel"),
    ("grpc.aio", "insecure_channel"),
    ("grpc.experimental.aio", "secure_channel"),
    ("grpc.experimental.aio", "insecure_channel"),
)

NETWORK_EVENTS = frozenset({
    "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr",
    "socket.getnameinfo", "socket.connect", "socket.sendto",
    "socket.sendmsg",
})

_THIS_HOST = socket.gethostname().lower()


def is_local(host: str) -> bool:
    """Return True only for localhost, own hostname, loopback, or unspecified addresses."""
    if host in ("", "localhost", _THIS_HOST):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    return address.is_loopback or address.is_unspecified


def is_local_target(target) -> bool:
    """Return True if a gRPC target stays local (Unix socket or local host before ?/#)."""
    target = str(target)
    if target.startswith(("unix:", "unix-abstract:")):
        return True
    host = target.split("?", 1)[0].split("#", 1)[0].rsplit("/", 1)[-1]
    if host.startswith("["):
        host = host[1:].split("]", 1)[0]
    elif host.count(":") == 1:
        host = host.rsplit(":", 1)[0]
    return "%" not in host and is_local(host.lower())


def audit_host(event: str, args) -> str | None:
    """Extract lowercase destination host from a socket audit event, or None if local/non-host."""
    if event in ("socket.getaddrinfo", "socket.gethostbyname",
                 "socket.gethostbyaddr"):
        host = args[0]
    elif event == "socket.getnameinfo" and isinstance(args[0], tuple):
        host = args[0][0]
    elif (event in ("socket.connect", "socket.sendto", "socket.sendmsg")
            and isinstance(args[1], tuple) and args[1]):
        host = args[1][0]
    else:
        return None
    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode("ascii", "replace")
    return str(host or "").lower()


PRELUDE = textwrap.dedent('''
    import atexit, importlib, json, os, sys
    from unittest import mock
    sys.path.insert(0, os.getcwd())
    from tests._real_app_probe import (
        CHANNEL_FACTORIES as _child_guard_factories,
        NETWORK_EVENTS as _child_guard_events,
        audit_host as _child_guard_audit_host,
        is_local as _child_guard_is_local,
        is_local_target as _child_guard_is_local_target,
    )

    _CHILD_GUARD_REACHED = []
    _CHILD_GUARD_DOORS = {}


    def _child_guard_no_credentials(*args, **kwargs):
        _CHILD_GUARD_REACHED.append("google.auth.default")
        raise RuntimeError("a probe child never looks up credentials")


    def _child_guard_channel(real):
        def guarded(target, *args, **kwargs):
            if not _child_guard_is_local_target(target):
                _CHILD_GUARD_REACHED.append(str(target))
                raise RuntimeError("a probe child never opens a channel out")
            return real(target, *args, **kwargs)
        return guarded


    def _child_guard_audit(event, args):
        if event not in _child_guard_events:
            return
        host = _child_guard_audit_host(event, args)
        if host is not None and not _child_guard_is_local(host):
            _CHILD_GUARD_REACHED.append("network " + host)
            raise RuntimeError("a probe child never opens the network")


    import google.auth
    import google.auth._default

    for _home, _name in _child_guard_factories:
        _owner = importlib.import_module(_home)
        _guarded = _child_guard_channel(getattr(_owner, _name))
        setattr(_owner, _name, _guarded)
        _CHILD_GUARD_DOORS[_home + "." + _name] = (_owner, _name, _guarded)
    for _owner, _door in ((google.auth, "google.auth.default"),
                          (google.auth._default, "google.auth._default.default")):
        _owner.default = _child_guard_no_credentials
        _CHILD_GUARD_DOORS[_door] = (_owner, "default", _child_guard_no_credentials)
    mock.patch("google.cloud.firestore.Client").start()


    def _child_guard_report():
        for _door, (_owner, _name, _guarded) in _CHILD_GUARD_DOORS.items():
            if getattr(_owner, _name, None) is not _guarded:
                _CHILD_GUARD_REACHED.append("guard disarmed: " + _door)
        _firestore = sys.modules.get("google.cloud.firestore")
        if _firestore is not None and not isinstance(_firestore.Client, mock.Mock):
            _CHILD_GUARD_REACHED.append("guard disarmed: google.cloud.firestore.Client")
        print("@@CHILD_GUARD@@" + json.dumps(_CHILD_GUARD_REACHED))
        sys.stdout.flush()


    # Registered FIRST, so it runs LAST: after the probe's own atexit
    # handlers, and after the interpreter has joined its non-daemon threads.
    atexit.register(_child_guard_report)
    sys.addaudithook(_child_guard_audit)
''')


def run_child(body: str, *, env: dict, timeout: int):
    """Run Python body in a subprocess under PRELUDE and return (CompletedProcess, reaches)."""
    child_env = without_proxies(
        {k: v for k, v in env.items() if k not in _STRIPPED_ENV})
    proc = subprocess.run(
        [sys.executable, "-c", PRELUDE + "\n" + body + "\n"],
        cwd=ATHENA, env=child_env, capture_output=True, text=True,
        encoding="utf-8", timeout=timeout,
    )
    assert proc.returncode == 0, proc.stderr[-3000:]
    guard = [l for l in proc.stdout.splitlines() if l.startswith(GUARD_MARKER)]
    assert len(guard) == 1, ("the child's guard did not report at exit",
                             proc.stderr[-3000:])
    return proc, json.loads(guard[0][len(GUARD_MARKER):])


def run_probe(body: str, marker: str, *, env: dict, timeout: int):
    """Run a real-app probe under PRELUDE, parse JSON after marker, and fail on guarded reaches."""
    proc, reached = run_child(body, env=env, timeout=timeout)
    assert reached == [], (
        "a real-app probe reached credentials, the network or a channel out, "
        "or disarmed its guard — keep its Firestore client a mock: %r"
        % (reached,))
    line = next(l for l in proc.stdout.splitlines() if l.startswith(marker))
    return json.loads(line[len(marker):])

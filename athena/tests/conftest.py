"""Suite-wide test isolation: removes production log handlers at module teardown and
blocks unpatched Firestore, outbound network, gRPC channels, and ADC lookups."""

import atexit
import importlib
import logging
import os
import sys
from unittest import mock

import google.auth
import google.auth._default
import google.auth.exceptions
import pytest

from tests._real_app_probe import (
    CHANNEL_FACTORIES,
    NETWORK_EVENTS,
    NO_PROXY,
    PROXY_VARIABLES,
    audit_host,
    is_local,
    is_local_target,
)


def _without_proxies() -> None:
    """Strip proxy vars and set NO_PROXY=* so every client connects directly."""
    for name in [name for name in os.environ
                 if name.lower() in PROXY_VARIABLES]:
        del os.environ[name]
    os.environ.update(NO_PROXY)


_without_proxies()

_ATHENA = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ATHENA)


def _after_the_session() -> None:
    """At exit, fail the process if any late guarded reach occurred."""
    problems = [f"during collection, {problem}"
                for problem in _drain(_COLLECTION_REACHES)]
    problems += [f"at exit, {problem}" for problem in _pending_reaches()]
    if problems:
        sys.stdout.flush()
        sys.stderr.write("".join(f"{problem}\n" for problem in problems))
        sys.stderr.flush()
        os._exit(1)


# Registered before models so atexit runs after model and test atexit handlers.
atexit.register(_after_the_session)

_CHANNEL_TARGETS: list[str] = []
_NETWORK_REACHES: list[str] = []
_CREDENTIAL_LOOKUPS: list[str] = []


def _guarded_channel(real):
    def guarded(target, *args, **kwargs):
        if not is_local_target(target):
            _CHANNEL_TARGETS.append(f"{target} ({_lookup_site()})")
            raise RuntimeError(f"tests never open a channel out ({target})")
        return real(target, *args, **kwargs)
    return guarded


def _guard_the_channel_factories() -> None:
    for home, name in CHANNEL_FACTORIES:
        owner = importlib.import_module(home)
        setattr(owner, name, _guarded_channel(getattr(owner, name)))


def _guarded_network(event, args) -> None:
    if event not in NETWORK_EVENTS:
        return
    host = audit_host(event, args)
    if host is None or is_local(host):
        return
    _NETWORK_REACHES.append(f"{host} ({_lookup_site()})")
    raise RuntimeError(f"tests never reach the network ({host})")


def _within(path: str, root: str) -> bool:
    return os.path.normcase(path).startswith(os.path.normcase(root) + os.sep)


def _envs_in(root: str, prefixes) -> list[str]:
    return sorted({os.path.abspath(prefix) for prefix in prefixes
                   if _within(os.path.abspath(prefix), root)})


# Exclude in-repo virtualenvs (.venv) from repository code.
_ENVS_IN_ATHENA = _envs_in(_ATHENA, (sys.prefix, sys.exec_prefix))


_PYTHON_HOMES = sorted({os.path.abspath(home) for home in (
    os.path.dirname(os.__file__), sys.prefix, sys.exec_prefix,
    sys.base_prefix, sys.base_exec_prefix)})


def _place(path: str) -> tuple[str, str]:
    """Classify a frame file as "ours", "library", or "other" with a short relative path."""
    if path.startswith("<"):
        return path, "library"
    path = os.path.abspath(path)
    parts = path.replace("\\", "/").split("/")
    for packages in ("site-packages", "dist-packages"):
        if packages in parts:
            last = len(parts) - 1 - parts[::-1].index(packages)
            return "/".join(parts[last + 1:]), "library"
    if _within(path, _ATHENA):
        short = os.path.relpath(path, _ATHENA).replace("\\", "/")
        in_an_env = any(_within(path, env) for env in _ENVS_IN_ATHENA)
        return short, "library" if in_an_env else "ours"
    python = any(_within(path, home) for home in _PYTHON_HOMES)
    return os.path.basename(path), "library" if python else "other"


def _lookup_site() -> str:
    """Return the innermost repository frame (or non-library frame) behind a guarded call."""
    frame = sys._getframe(1).f_back
    caller = other = None
    while frame is not None:
        short, kind = _place(frame.f_code.co_filename)
        site = f"{short}:{frame.f_lineno}"
        caller = caller or site
        if kind == "ours" and short != "tests/conftest.py":
            return site
        if kind == "other":
            other = other or site
        frame = frame.f_back
    return other or caller or "?"


def _guarded_default(*args, **kwargs):
    _CREDENTIAL_LOOKUPS.append(_lookup_site())
    raise google.auth.exceptions.DefaultCredentialsError(
        "tests never look up credentials (tests/conftest.py)")


_COLLECTION_REACHES: list[str] = []
_FAILED_BY_THE_GUARD: dict[str, BaseException] = {}


def _drain(records: list[str]) -> list[str]:
    """Atomically copy and delete currently queued items so concurrent appends stay."""
    taken = records[:]
    del records[:len(taken)]
    return taken


def _pending_reaches() -> list[str]:
    problems = []
    targets = _drain(_CHANNEL_TARGETS)
    if targets:
        problems.append(
            f"opened a gRPC channel to {sorted(set(targets))}: stub the read, "
            "or install tests/_fake_firestore — a real client reaches "
            "production, or the outside"
        )
    hosts = _drain(_NETWORK_REACHES)
    if hosts:
        problems.append(
            f"reached the network: {sorted(set(hosts))}: stub the client or "
            "its transport — a real request leaves this machine"
        )
    sites = _drain(_CREDENTIAL_LOOKUPS)
    if sites:
        problems.append(
            "looked up credentials (google.auth.default) from "
            f"{sorted(set(sites))}: stub the client or its credentials — on "
            "a workstation that reads the developer's ADC and runs gcloud, "
            "on Cloud Build the build's own account"
        )
    return problems


# Pre-bind names read by _after_the_session so import errors fail cleanly.
_guard_the_channel_factories()
sys.addaudithook(_guarded_network)
google.auth.default = _guarded_default
google.auth._default.default = _guarded_default

# Import models only after every guard is live (module-level db init).
with mock.patch("google.cloud.firestore.Client"):
    import models  # noqa: E402

assert isinstance(models.db, mock.MagicMock), type(models.db)


def _fail_on_reaches(item) -> None:
    problems = _pending_reaches()
    if problems:
        failure = pytest.fail.Exception("; ".join(problems))
        _FAILED_BY_THE_GUARD[item.nodeid] = failure
        raise failure


def pytest_collection_finish(session):
    _COLLECTION_REACHES.extend(_pending_reaches())


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    try:
        result = yield
    except (KeyboardInterrupt, pytest.exit.Exception):
        raise
    except BaseException:
        _fail_on_reaches(item)
        raise
    _fail_on_reaches(item)
    return result


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    # Report guard failures even under xfail or unittest TestCase teardown outcomes.
    report = yield
    failure = (_FAILED_BY_THE_GUARD.pop(item.nodeid, None)
               if call.when == "teardown" else None)
    if failure is None:
        return report
    if hasattr(report, "wasxfail"):
        del report.wasxfail
    if call.excinfo is None or call.excinfo.value is not failure:
        if report.outcome != "failed":
            report.longrepr = str(failure)
        elif hasattr(report.longrepr, "addsection"):
            report.longrepr.addsection(
                "Guard of tests/conftest.py", str(failure))
        else:
            report.longrepr = f"{report.longreprtext}\n\n{failure}"
    report.outcome = "failed"
    return report


@pytest.hookimpl(wrapper=True)
def pytest_sessionfinish(session):
    # Wrap pytest session teardown so interrupted-run finalizers are still checked.
    try:
        result = yield
    except pytest.exit.Exception as stop:
        if _report_what_no_test_owns(session) and not stop.returncode:
            stop.returncode = pytest.ExitCode.TESTS_FAILED
        raise
    except BaseException:
        _report_what_no_test_owns(session)
        raise
    _report_what_no_test_owns(session)
    return result


def _report_what_no_test_owns(session) -> bool:
    problems = [f"during collection, {problem}"
                for problem in _drain(_COLLECTION_REACHES)]
    problems += [f"after the last test's check, {problem}"
                 for problem in _pending_reaches()]
    if not problems:
        return False
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_line("")
        for problem in problems:
            reporter.write_line(problem, red=True)
    else:
        for problem in problems:
            print(problem, file=sys.stderr)
    if session.exitstatus in (pytest.ExitCode.OK,
                              pytest.ExitCode.NO_TESTS_COLLECTED):
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
    return True


def _is_production_handler(handler: logging.Handler) -> bool:
    """Match RedactionFilter by name so Flask is not imported during test collection."""
    return any(
        type(f).__name__ == "RedactionFilter"
        and type(f).__module__.endswith("logging_setup")
        for f in handler.filters
    )


@pytest.fixture(autouse=True, scope="module")
def _no_module_leaves_the_production_log_chain():
    root = logging.getLogger()
    level = root.level
    yield
    for handler in list(root.handlers):
        if _is_production_handler(handler):
            root.removeHandler(handler)
    root.setLevel(level)

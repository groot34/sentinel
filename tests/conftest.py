"""Isolate the test suite from ambient ``.env`` / process-environment leakage.

Several Sentinel entry points call ``dotenv.load_dotenv()`` — most notably
``core.llm.groq`` at module import time, and ``api.__main__.main()`` /
``api.event_worker.worker.main()`` at startup. ``load_dotenv()`` injects every
variable from a developer's local ``.env`` into ``os.environ`` (without
overriding variables already set), so on a machine where ``.env`` configures
PostgreSQL or enables API auth, the whole pytest process inherits those values.
Tests asserting default configuration (filesystem persistence, auth disabled,
incident-dir defaults) then fail locally while CI — which has no ``.env`` —
stays green.

This module snapshots ``os.environ`` at conftest import time. Pytest imports
``conftest.py`` before any test module in this directory, so the snapshot is
taken before the ``groq`` import side effect can run. An autouse fixture then
restores that baseline around every test:

* variables injected after the snapshot (e.g. from ``.env``) are removed,
* baseline variables mutated mid-test are restored,
* ``monkeypatch``/``setenv`` inside tests are unaffected — they apply after
  fixture setup and are undone by their own teardown,
* variables legitimately exported in the shell before pytest starts (e.g.
  ``SENTINEL_DATABASE_URL`` for the live PostgreSQL suite) are part of the
  baseline and are preserved.
"""

from __future__ import annotations

import os

import pytest

# Mission 28.1.2: API routes resolve request ownership from an explicit
# identity (SENTINEL_DEFAULT_USER_ID / SENTINEL_API_KEY_USER_ID, or a
# request.state principal injected by future auth middleware). The
# pre-existing fixtures in this suite model pre-ownership (legacy) data, so
# the test deployment opts in to the ``legacy`` identity explicitly — the
# same trusted mapping an operator configures in production. Ownership
# tests override this per-app via ``create_app(default_user_id=...)`` or a
# request.state principal. Set before the baseline snapshot so it is
# restored around every test like any other baseline variable.
os.environ.setdefault("SENTINEL_DEFAULT_USER_ID", "legacy")

#: ``os.environ`` captured before any test module (and therefore before the
#: ``core.llm.groq`` import-time ``load_dotenv()``) can run.
_BASELINE_ENV: dict[str, str] = dict(os.environ)


#: Prefixes pytest itself injects into ``os.environ`` during the run
#: (``PYTEST_CURRENT_TEST`` is set per-test, after the baseline snapshot).
#: These are never treated as leaked configuration.
_PYTEST_ENV_PREFIX = "PYTEST"


def _is_pytest_internal(key: str) -> bool:
    return key.startswith(_PYTEST_ENV_PREFIX)


def _restore_baseline_env() -> None:
    """Remove post-snapshot variables and restore mutated baseline values."""
    for key in [k for k in os.environ if k not in _BASELINE_ENV]:
        if not _is_pytest_internal(key):
            os.environ.pop(key, None)
    for key, value in _BASELINE_ENV.items():
        if os.environ.get(key) != value:
            os.environ[key] = value


@pytest.fixture(autouse=True)
def _isolate_process_environment():
    """Restore the pre-session environment before and after every test."""
    _restore_baseline_env()
    yield
    _restore_baseline_env()

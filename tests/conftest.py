import sys
import tempfile
from collections.abc import Iterator
from typing import TextIO

import pytest
from leanwarp_cloud import agents


@pytest.fixture(autouse=True)
def _connecting_starts_no_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """As in CI, wherever the tests run; the early-start tests turn it on."""
    monkeypatch.setenv("CI", "true")


@pytest.fixture(autouse=True)
def _connect_leaves_this_machines_skills(monkeypatch: pytest.MonkeyPatch) -> None:
    """A connect in a test never refreshes the skills in the real home folder."""
    monkeypatch.setattr(agents, "refresh_skills", lambda: None)


@pytest.fixture
def mcp_errlog() -> Iterator[TextIO]:
    # stdio_client captures stderr at import. Under pytest that stream may
    # have no fileno for the subprocess. Keep diagnostics in pytest's report.
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as log:
        yield log
        log.seek(0)
        sys.stderr.write(log.read())

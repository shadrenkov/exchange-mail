"""Shared test configuration.

The MCP tools are async, so the tests that call them need an event loop. anyio's plugin
supplies one; pinning the backend keeps the tests from running twice, once per backend.

And no test may reach Exchange. This feature is the first that writes there, and a test that
sends a reply from a live corporate mailbox cannot be taken back (FR-012, research D11).
"""

import pytest
from exchangelib.services.common import EWSService


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def no_exchange(monkeypatch):
    """Fail any test that tries to talk to Exchange, naming the service it asked for.

    Blocking at `EWSService._get_response` catches everything that leaves the process, since
    every request `exchangelib` makes — a send, a flag, a sync, a calendar read — goes through
    it. A test that fails here wants a stand-in, never an exemption from this fixture.
    """

    def refuse(self, *args, **kwargs):
        pytest.fail(
            f"a test reached Exchange: {type(self).__name__}. "
            "Use a stand-in for the `ews` function under test — nothing in the suite may "
            "reach a live mailbox (FR-012)."
        )

    monkeypatch.setattr(EWSService, "_get_response", refuse, raising=False)

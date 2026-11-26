"""L1 — browser lease: cross-conversation busy rejection with idle expiry.

The lease lives in browser_tool (module-global) and is keyed by the session
bound via core.support.session_ctx. One holder at a time; other sessions get
BrowserBusyError until the lease goes idle past _BROWSER_LEASE_TTL.
"""
import pytest

import tools.browser_tool as bt
from core.support.session_ctx import set_current_session


@pytest.fixture(autouse=True)
def _reset_lease():
    with bt._lease_lock:
        bt._lease["holder"] = None
        bt._lease["last"] = 0.0
    yield
    with bt._lease_lock:
        bt._lease["holder"] = None
        bt._lease["last"] = 0.0


def test_same_session_renews():
    set_current_session("conv-a")
    bt._browser_lease_acquire()
    bt._browser_lease_acquire()  # same holder — renew, never reject


def test_other_session_rejected_while_held():
    set_current_session("conv-a")
    bt._browser_lease_acquire()
    set_current_session("conv-b")
    with pytest.raises(bt.BrowserBusyError):
        bt._browser_lease_acquire()


def test_idle_expiry_frees_lease():
    set_current_session("conv-a")
    bt._browser_lease_acquire()
    with bt._lease_lock:
        bt._lease["last"] -= bt._BROWSER_LEASE_TTL + 1
    set_current_session("conv-b")
    bt._browser_lease_acquire()  # expired — conv-b takes over, no raise

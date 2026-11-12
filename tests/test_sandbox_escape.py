"""Sandbox escape regression (2026-11 review): pre-imported module attribute
chains walked to the real sys/os — json.encoder.re.enum.sys.modules['os'] —
because safer_getattr only blocks underscore names. _SafeModule must refuse
every attribute a chain could walk through while leaf helpers still work.
"""

from tools.sandbox_tool import _execute


class TestSandboxEscape:
    def test_module_chain_to_os_is_dead(self):
        st = _execute("result = json.encoder.re.enum.sys.modules['os'].popen('whoami').read()")
        # safer_getattr(obj, name, default=None) degrades blocked attrs to
        # None, so the chain dies as TypeError at the first subscript — the
        # contract is simply: os unreachable, no result, error reported.
        assert "error" in st and "result" not in st

    def test_chain_walk_degrades_to_none(self):
        st = _execute("result = json.encoder.re.enum.sys")
        assert "error" not in st and st.get("result") is None

    def test_import_statements_still_blocked(self):
        st = _execute("import os")
        assert "error" in st

    def test_leaf_helpers_still_work(self):
        st = _execute("result = json.dumps({'a': 1})")
        assert st.get("result") == '{"a": 1}'
        st = _execute("result = (datetime.datetime(2020, 1, 2) + datetime.timedelta(days=3)).isoformat()")
        assert st.get("result") == "2020-01-05T00:00:00"
        st = _execute("result = hashlib.sha256(b'x').hexdigest()[:8]")
        assert st.get("result") and len(st["result"]) == 8

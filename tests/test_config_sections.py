"""Config allowlist regression (2026-11 review): sections read elsewhere
(web/browser/cli/redact) were missing from both _parse_config_file loops and
silently vanished on load — web tools were check_fn-dropped for every user
who followed config.example.yaml.
"""

import os

from core.config import load_config

YAML = """\
web:
  tavily:
    api_key: k1
browser:
  cdp_port: 9223
cli:
  no_ansi: true
redact:
  enabled: false
mock:
  enabled: true
  scenarios:
    - match: "a"
      turns:
        - content: hi
"""


def test_documented_sections_survive_load(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text(YAML, encoding="utf-8")
    cfg = load_config(str(p))
    assert cfg["web"] == {"tavily": {"api_key": "k1"}}
    assert cfg["browser"] == {"cdp_port": 9223}
    assert cfg["cli"] == {"no_ansi": True}
    assert cfg["redact"] == {"enabled": False}
    assert cfg["mock"] == {"enabled": True,
                           "scenarios": [{"match": "a", "turns": [{"content": "hi"}]}]}


def test_missing_sections_default_to_empty(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("model: m\n", encoding="utf-8")
    cfg = load_config(str(p))
    for sec in ("web", "browser", "cli", "redact", "mock"):
        assert cfg[sec] == {}
    assert not os.path.exists(str(p) + ".bak")

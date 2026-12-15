"""image_render (tools/image_render_tool.py): the one deterministic
content/data → PNG tool. source=data renders real (tiny) matplotlib charts;
source=mermaid/html/markdown snapshot through a real headless chromium
(Playwright + system Chrome/Edge are the deployment's browser baseline).

Output location is tool-owned (charts/<conv_id>/ under AGENT_HOME) — the
schema carries no output param, so tests monkeypatch AGENT_HOME into tmp.
"""

import json

import pytest

from tools import image_render_tool


@pytest.fixture(autouse=True)
def _isolate_charts(tmp_path, monkeypatch):
    """Redirect AGENT_HOME so renders land in tmp, never the real home."""
    import core.config as config
    monkeypatch.setattr(config, "AGENT_HOME", str(tmp_path / "agent-home"))
    yield tmp_path / "agent-home" / "charts"


def _render(**overrides):
    """context is a dispatch kwarg, not an args member — split it out."""
    context = overrides.pop("context", None)
    kw = {"context": context} if context else {}
    return json.loads(image_render_tool._image_render(dict(overrides), **kw))


# ---- source=data (matplotlib) ----

matplotlib = pytest.importorskip("matplotlib", reason="data charts need matplotlib")


def _data_args(**overrides):
    args = {
        "source": "data", "chart_type": "bar",
        "labels": ["一月", "二月", "三月"],
        "series": [{"name": "收入", "data": [3, 5, 4]}],
        "title": "季度收入（示例）",
    }
    args.update(overrides)
    return args


def test_data_bar_renders_png(_isolate_charts):
    r = _render(**_data_args())
    assert r.get("path", "").endswith(".png")
    assert r["path"].startswith(str(_isolate_charts))
    from pathlib import Path
    assert Path(r["path"]).stat().st_size > 5_000
    assert r["source"] == "data"


def test_data_lands_in_conversation_charts_dir(_isolate_charts):
    # Tool-owned path: charts/<conv tail>/ — even when the model passes a
    # scratch-style path (no output param exists to carry one).
    r = _render(**_data_args(),
                context={"session_key": "agent:main:serve:dm:conv-abc123"})
    assert "conv-abc123" in r["path"]
    assert "scratch" not in r["path"]


def test_data_gateway_hint_routes_to_send_image(_isolate_charts):
    r = _render(**_data_args(), context={"platform": "wecom"})
    assert "send_image" in r["hint"]


def test_data_line_multi_series(_isolate_charts):
    r = _render(**_data_args(chart_type="line",
                             series=[{"name": "A", "data": [1, 4, 2]},
                                     {"name": "B", "data": [3, 2, 5]}]))
    assert r.get("chart_type") == "line"


def test_data_pie_renders(_isolate_charts):
    r = _render(**_data_args(chart_type="pie",
                             series=[{"name": "份额", "data": [45, 30, 25]}]))
    assert "path" in r


def test_data_validation_errors(_isolate_charts):
    r = _render(source="data", labels=["a"], series=[{"data": [1]}])
    assert "chart_type" in r["error"]
    r = _render(source="data", chart_type="pie", labels=["a", "b"],
                series=[{"data": [1]}, {"data": [2]}])
    assert "exactly one series" in r["error"]
    r = _render(source="data", chart_type="bar", labels=["a", "b"],
                series=[{"data": [1]}])
    assert "must match" in r["error"]
    r = _render(source="data", chart_type="bar", labels=["a"],
                series=[{"data": ["x"]}])
    assert "numeric" in r["error"]


# ---- source=mermaid/html/markdown (headless browser) ----
# 每个测试真起一次 Playwright+系统 Chrome（~5s），默认跳过，按需 -m render。

pytest.importorskip("playwright", reason="content snapshots need playwright")
pytest.importorskip("markdown", reason="markdown source needs the markdown lib")


@pytest.mark.render
def test_html_kind_renders_png(_isolate_charts):
    r = _render(source="html",
                content="<h2>部署结果</h2><p>成功 <b>3</b> 个，失败 <b>1</b> 个</p>")
    assert r.get("path", "").endswith(".png")
    from pathlib import Path
    assert Path(r["path"]).stat().st_size > 2_000


@pytest.mark.render
def test_markdown_kind_renders_table(_isolate_charts):
    r = _render(source="markdown",
                content="| 服务 | 状态 |\n|---|---|\n| api | ✅ |\n| web | ❌ |")
    assert "path" in r


@pytest.mark.render
def test_mermaid_kind_renders_diagram(_isolate_charts):
    r = _render(source="mermaid",
                content='flowchart LR\n  A["客户端"] --> B["网关"]\n  B --> C["服务"]')
    assert "path" in r
    from pathlib import Path
    assert Path(r["path"]).stat().st_size > 5_000  # a real diagram, not blank


@pytest.mark.render
def test_mermaid_syntax_error_reports(_isolate_charts):
    r = _render(source="mermaid", content="flowchart LR\n  A -->-> bad [")
    assert "error" in r


def test_content_validation_errors(_isolate_charts):
    r = _render(source="html")
    assert "exactly one of content or file" in r["error"]
    r = _render(source="pdf", content="x")
    assert "source must be one of" in r["error"]
    r = _render(source="markdown", file="no-such-file.md")
    assert "not found" in r["error"].lower()

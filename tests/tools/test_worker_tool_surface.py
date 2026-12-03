"""Worker tool surface (2026-10-05): eager MCP servers + no execute_code where it is always blocked."""
from __future__ import annotations

import pytest

from tools import tool_search as ts


def _td(name):
    return {"type": "function", "function": {"name": name, "description": "d", "parameters": {"type": "object", "properties": {}}}}


def test_config_parses_eager_servers():
    cfg = ts.ToolSearchConfig.from_raw({"eager_servers": ["Playwright", " playwright ", "", "x"]})
    assert cfg.eager_servers == ("playwright", "x")
    assert ts.ToolSearchConfig.from_raw({"eager_servers": "playwright"}).eager_servers == ("playwright",)
    assert ts.ToolSearchConfig.from_raw({}).eager_servers == ()
    assert ts.ToolSearchConfig.from_raw(None).eager_servers == ()
    assert ts.ToolSearchConfig.from_raw(True).eager_servers == ()


def test_eager_server_tools_stay_visible(monkeypatch):
    # Pre-existing test bug (not this card's change): is_deferrable_tool_name takes
    # (name, defer_tools) since the defer-tools-override param was added, but this lambda
    # only accepted one positional arg, so classify_tools(defs, eager_servers=...) raised
    # TypeError before any eager_servers behavior was even exercised. No lesson matched
    # "takes 1 positional argument but 2 were given"; recording this fix inline.
    monkeypatch.setattr(ts, "is_deferrable_tool_name", lambda n, d=None: n.startswith("mcp__"))
    defs = [_td("terminal"), _td("mcp__playwright__browser_click"), _td("mcp__cloudflare__dns_list")]
    visible, deferrable = ts.classify_tools(defs, eager_servers=("playwright",))
    assert [d["function"]["name"] for d in visible] == ["terminal", "mcp__playwright__browser_click"]
    assert [d["function"]["name"] for d in deferrable] == ["mcp__cloudflare__dns_list"]


def test_no_eager_servers_is_unchanged(monkeypatch):
    monkeypatch.setattr(ts, "is_deferrable_tool_name", lambda n, d=None: n.startswith("mcp__"))
    defs = [_td("terminal"), _td("mcp__playwright__browser_click"), _td("mcp__cloudflare__dns_list")]
    visible, deferrable = ts.classify_tools(defs, eager_servers=())
    assert [d["function"]["name"] for d in visible] == ["terminal"]
    assert len(deferrable) == 2


@pytest.mark.parametrize("single,mode,expected", [
    (True, "deny", True), (True, "approve", False), (False, "deny", False),
])
def test_execute_code_hidden_only_when_always_blocked(monkeypatch, single, mode, expected):
    import model_tools
    import tools.approval as ap
    monkeypatch.setattr(ap, "_is_single_query_approval_context", lambda: single)
    monkeypatch.setattr(ap, "_get_single_query_approval_mode", lambda: mode)
    assert model_tools._single_query_execute_code_denied() is expected


def test_eager_matches_plugin_toolset_name(monkeypatch):
    class E:
        def __init__(self, toolset): self.toolset = toolset
    import tools.registry as reg
    monkeypatch.setattr(reg.registry, "get_entry", lambda n: E("kanban") if n == "kanban_comment" else E("other"))
    assert ts._is_eager_server_tool("kanban_comment", ("kanban",)) is True
    assert ts._is_eager_server_tool("other_tool", ("kanban",)) is False


# ── t_857b9700: the kanban verbs sessions kept re-describing are directly visible ─────────────
# These use the real registry and real ``get_tool_definitions``: a fake registry holding only
# the named verbs hid that promoting the whole kanban toolset exposed 17-19 tools.

_EAGER_KANBAN = frozenset({
    "kanban_list", "kanban_show", "kanban_comment", "kanban_create",
    "kanban_lessons", "kanban_promote_lesson", "kanban_retire_lesson",
})


@pytest.fixture
def _isolated_kanban(monkeypatch, tmp_path):
    import os
    for key in [k for k in os.environ if k.startswith("HERMES_KANBAN_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("toolsets: [kanban]\n")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))


def _assemble(toolsets, **overrides):
    import model_tools
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    from tools.registry import invalidate_check_fn_cache
    invalidate_check_fn_cache()
    raw = model_tools.get_tool_definitions(enabled_toolsets=toolsets, skip_tool_search_assembly=True)
    cfg = ts.ToolSearchConfig.from_raw({**DEFAULT_CONFIG["tools"]["tool_search"], **overrides})
    return raw, ts.assemble_tool_defs(raw, context_length=200_000, config=cfg).tool_defs


def _names(defs):
    return {d["function"]["name"] for d in defs}


def test_config_parses_eager_tools():
    cfg = ts.ToolSearchConfig.from_raw({"eager_tools": [" kanban_show ", "kanban_show", "", 3]})
    assert cfg.eager_tools == ("kanban_show",)
    assert set(ts.ToolSearchConfig.from_raw({}).eager_tools) == _EAGER_KANBAN
    assert ts.ToolSearchConfig.from_raw({"eager_tools": []}).eager_tools == ()
    assert ts.ToolSearchConfig.from_raw({"eager_servers": []}).eager_tools == ()
    assert set(ts.ToolSearchConfig.from_raw({"eager_servers": ["playwright"]}).eager_tools) == _EAGER_KANBAN


@pytest.mark.parametrize("user_yaml, expect_visible", [
    ("", True),
    ("tools:\n  tool_search:\n    eager_servers: []\n", False),
    ("tools:\n  tool_search:\n    eager_tools: []\n", False),
    ("tools:\n  tool_search:\n    eager_servers: []\n    eager_tools: [kanban_show]\n", True),
])
def test_profile_config_opt_out_through_real_loader(_isolated_kanban, tmp_path, user_yaml, expect_visible):
    """The merged (defaults + profile YAML) config, as a live session loads it."""
    (tmp_path / "config.yaml").write_text("toolsets: [kanban]\n" + user_yaml)
    import model_tools
    from tools.registry import invalidate_check_fn_cache
    invalidate_check_fn_cache()
    raw = model_tools.get_tool_definitions(enabled_toolsets=["terminal", "file", "kanban"],
                                           skip_tool_search_assembly=True)
    out = ts.assemble_tool_defs(raw, context_length=200_000, config=ts.load_config()).tool_defs
    visible = {n for n in _names(out) if n.startswith("kanban_")}
    assert bool(visible) is expect_visible, visible
    if "[kanban_show]" in user_yaml:
        assert visible == {"kanban_show"}


@pytest.mark.parametrize("worker", [False, True])
def test_only_named_kanban_verbs_become_visible(_isolated_kanban, monkeypatch, worker):
    if worker:
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_00000000")
    toolsets = ["terminal", "file", "kanban"]
    raw, before = _assemble(toolsets, eager_tools=[])
    _, after = _assemble(toolsets)
    held = {n for n in _names(raw) if n.startswith("kanban_")}
    assert not held & _names(before)
    visible = {n for n in _names(after) if n.startswith("kanban_")}
    assert visible == held & _EAGER_KANBAN
    assert {"kanban_show", "kanban_comment", "kanban_create"} <= visible
    assert held - visible  # the rest of the toolset stays behind the bridge
    assert len(after) - len(before) == len(visible)
    assert _assemble(toolsets)[1] == after  # stable array


def test_session_without_kanban_toolset_is_unaffected(_isolated_kanban):
    toolsets = ["terminal", "file", "web"]
    assert _assemble(toolsets, eager_tools=[])[1] == _assemble(toolsets)[1]

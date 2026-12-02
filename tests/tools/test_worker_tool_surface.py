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


# ── t_857b9700 (Erika ingress category 2: stop kanban tool-schema rediscovery) ──────────────
#
# Baseline (Erika state.db, 7 days to 2026-12-02): tool_search + tool_describe = 23/125 (18.4%)
# of all tool calls in kanban sessions, 373/1686 (22.1%) in cron sessions -- mostly re-describing
# the same handful of kanban verbs every session. Fix: default `tools.tool_search.eager_servers`
# now includes "kanban" (hermes_cli/config_defaults.py), so a session that already holds the
# kanban toolset gets those verbs directly in its tool array instead of behind tool_search/
# tool_describe. A session without the kanban toolset has no kanban_* tools to move, so it is
# byte-for-byte unaffected. No config.yaml edit: six lead profiles already set this by hand in
# their own config.yaml (`eager_servers: [playwright, kanban]`); this only changes the shared
# code default that `default`/`erika`/`overall_manager` (no profile override) were missing.

class _FakeRegistryEntry:
    def __init__(self, toolset):
        self.toolset = toolset


def _patch_registry_toolsets(monkeypatch, mapping):
    """Fake tools.registry.registry.get_entry(name).toolset per ``mapping`` (default 'other')."""
    import tools.registry as reg
    monkeypatch.setattr(reg.registry, "get_entry",
                        lambda n: _FakeRegistryEntry(mapping.get(n, "other")))


def _erika_like_session_tool_defs():
    """Core tools this session can always reach + the kanban verbs an Erika/kanban-toolset
    session holds (the exact names named in t_857b9700's baseline) + one unrelated deferrable
    plugin tool, so the bridge still has something to defer after the fix -- matching the real
    baseline, where kanban sessions still spend *some* tool_search budget on non-kanban tools."""
    core = [_td(n) for n in ("terminal", "read_file", "write_file")]
    kanban = [_td(n) for n in (
        "kanban_list", "kanban_show", "kanban_comment", "kanban_create",
        "kanban_lessons", "kanban_promote_lesson", "kanban_retire_lesson",
    )]
    other_plugin = [_td("mcp__cloudflare__dns_list")]
    return core, kanban, other_plugin


def test_default_config_makes_kanban_eager():
    """Regression guard on the fix itself: DEFAULT_CONFIG is what every profile without its own
    `tools.tool_search.eager_servers` override inherits (default/erika/overall_manager included)."""
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    assert DEFAULT_CONFIG["tools"]["tool_search"]["eager_servers"] == ["kanban"]
    cfg = ts.ToolSearchConfig.from_raw(DEFAULT_CONFIG["tools"]["tool_search"])
    assert cfg.eager_servers == ("kanban",)


def test_kanban_verbs_visible_for_session_holding_kanban_toolset(monkeypatch):
    """Fresh-session assembly, Erika-like (holds the kanban toolset): before the fix the kanban
    verbs sit behind tool_search; after, they are in the directly-visible array. The other
    deferrable tool (not kanban) stays deferred either way -- this is scoped to kanban only."""
    core, kanban, other = _erika_like_session_tool_defs()
    mapping = {t["function"]["name"]: "terminal" for t in core}
    mapping.update({t["function"]["name"]: "kanban" for t in kanban})
    mapping.update({t["function"]["name"]: "mcp-cloudflare" for t in other})
    _patch_registry_toolsets(monkeypatch, mapping)
    monkeypatch.setattr(ts, "_DIRECT_SURFACE_TOOLSETS", frozenset({"terminal"}))
    defs = core + kanban + other
    core_names = {t["function"]["name"] for t in core}
    kanban_names = {t["function"]["name"] for t in kanban}

    before_visible, _before_deferrable = ts.classify_tools(defs, eager_servers=())
    after_visible, after_deferrable = ts.classify_tools(defs, eager_servers=("kanban",))

    before_visible_names = {d["function"]["name"] for d in before_visible}
    after_visible_names = {d["function"]["name"] for d in after_visible}
    assert before_visible_names == core_names  # old default: kanban verbs deferred behind the bridge
    assert after_visible_names == core_names | kanban_names  # new default: kanban verbs visible directly
    assert {d["function"]["name"] for d in after_deferrable} == {"mcp__cloudflare__dns_list"}
    assert len(after_visible) - len(before_visible) == len(kanban)


def test_session_without_kanban_toolset_is_unaffected(monkeypatch):
    """A session that never held the kanban toolset has no kanban_* tools to move: the
    eager_servers default must not change its classification at all."""
    core, _kanban, other = _erika_like_session_tool_defs()
    mapping = {t["function"]["name"]: "terminal" for t in core}
    mapping.update({t["function"]["name"]: "mcp-cloudflare" for t in other})
    _patch_registry_toolsets(monkeypatch, mapping)
    monkeypatch.setattr(ts, "_DIRECT_SURFACE_TOOLSETS", frozenset({"terminal"}))
    defs = core + other

    before = ts.classify_tools(defs, eager_servers=())
    after = ts.classify_tools(defs, eager_servers=("kanban",))
    assert before == after


def test_assemble_tool_defs_array_size_before_after(monkeypatch):
    """Before/after model-visible tool array size for the same fresh-session tool_defs: the
    bridge (tool_search/tool_describe/tool_call) stays present both times because the unrelated
    plugin tool is still deferred, but the array grows by exactly the number of kanban verbs
    moved from behind the bridge into direct visibility."""
    core, kanban, other = _erika_like_session_tool_defs()
    mapping = {t["function"]["name"]: "terminal" for t in core}
    mapping.update({t["function"]["name"]: "kanban" for t in kanban})
    mapping.update({t["function"]["name"]: "mcp-cloudflare" for t in other})
    _patch_registry_toolsets(monkeypatch, mapping)
    monkeypatch.setattr(ts, "_DIRECT_SURFACE_TOOLSETS", frozenset({"terminal"}))
    defs = core + kanban + other
    kanban_names = {t["function"]["name"] for t in kanban}

    before_cfg = ts.ToolSearchConfig.from_raw({"eager_servers": []})
    after_cfg = ts.ToolSearchConfig.from_raw({"eager_servers": ["kanban"]})
    before = ts.assemble_tool_defs(defs, config=before_cfg)
    after = ts.assemble_tool_defs(defs, config=after_cfg)

    assert before.activated and after.activated  # bridge present both times
    before_names = {d["function"]["name"] for d in before.tool_defs}
    after_names = {d["function"]["name"] for d in after.tool_defs}
    assert not (kanban_names & before_names)  # before: kanban verbs are NOT in the model-visible array
    assert kanban_names <= after_names  # after: they are, directly
    assert len(after.tool_defs) - len(before.tool_defs) == len(kanban)

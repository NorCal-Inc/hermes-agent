"""Fork regression (category 9, t_ae87c65e): Desktop/TUI chat sessions of the configured
orchestrator profile carry the delegate-only ``executive`` toolset.

Christopher 2026-12-15 (SMS reply Y2320) authorized limiting Erika in BOTH Desktop and
gateway chat to delegate-only tools: no terminal, code execution, web/browser research or
file mutation; she cards that work to workers and reports back.

The gate lives in ``tui_gateway.agent_factory._load_enabled_toolsets`` because the
Hermes Desktop app resolves toolsets there, not via ``gateway.session_execution``.
Kanban worker dispatch (``_resolve_worker_cli_toolsets``) and cron ticks use other
paths and must keep their full toolsets.
"""

import pytest

from tui_gateway import server


@pytest.fixture
def fake_erika(monkeypatch):
    """Make the active profile erika and the configured orchestrator erika."""
    import gateway.session_execution as se
    import hermes_cli.profiles as prof

    monkeypatch.delenv("HERMES_TUI_TOOLSETS", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr(se, "_norcal_configured_executive_profile_explicit", lambda: "erika")
    monkeypatch.setattr(se, "_norcal_configured_executive_profile", lambda: "erika")
    monkeypatch.setattr(prof, "current_profile_name", lambda default=None: "erika")
    return monkeypatch


class TestThinExecutiveDesktopToolset:

    def test_erika_desktop_chat_gets_executive_toolset(self, fake_erika):
        toolsets = server._load_enabled_toolsets("desktop")
        assert "executive" in toolsets
        # The delegation-only boundary: raw execution primitives stay off.
        for denied in ("terminal", "code_execution", "file", "web", "browser", "memory"):
            assert denied not in toolsets
        # Client surface toolsets still fold in for the desktop client.
        assert "desktop_ui" in toolsets

    def test_helper_returns_executive_for_desktop_and_tui(self, fake_erika):
        for plat in ("desktop", "tui"):
            toolsets = server._norcal_thin_executive_desktop_toolsets(plat)
            assert toolsets is not None and "executive" in toolsets
            assert "terminal" not in toolsets and "code_execution" not in toolsets

    def test_other_profile_is_untouched(self, monkeypatch):
        import gateway.session_execution as se
        import hermes_cli.profiles as prof

        monkeypatch.delenv("HERMES_TUI_TOOLSETS", raising=False)
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        monkeypatch.setattr(se, "_norcal_configured_executive_profile_explicit", lambda: "erika")
        monkeypatch.setattr(se, "_norcal_configured_executive_profile", lambda: "erika")
        monkeypatch.setattr(prof, "current_profile_name", lambda default=None: "default")
        assert server._norcal_thin_executive_desktop_toolsets("desktop") is None

    def test_unset_orchestrator_profile_leaves_default_desktop_untouched(self, monkeypatch):
        """Stock installs (no kanban.orchestrator_profile) must keep their Desktop toolsets.

        Regression: the desktop gate originally reused the gateway lookup, whose
        "default" fallback then capped every install's default-profile Desktop chat
        and broke the existing gui_surface_toolsets / tools_readback_scope tests.
        """
        import gateway.session_execution as se
        import hermes_cli.profiles as prof

        monkeypatch.delenv("HERMES_TUI_TOOLSETS", raising=False)
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        monkeypatch.setattr(se, "_norcal_configured_executive_profile_explicit", lambda: "")
        monkeypatch.setattr(se, "_norcal_configured_executive_profile", lambda: "default")
        monkeypatch.setattr(prof, "current_profile_name", lambda default=None: "default")
        assert server._norcal_thin_executive_desktop_toolsets("desktop") is None
        toolsets = server._load_enabled_toolsets("desktop")
        assert "executive" not in (toolsets or [])

    def test_kanban_worker_env_never_gets_the_gate(self, fake_erika):
        fake_erika.setenv("HERMES_KANBAN_TASK", "t_1234")
        assert server._norcal_thin_executive_desktop_toolsets("desktop") is None

    def test_explicit_operator_pin_still_wins(self, fake_erika):
        fake_erika.setenv("HERMES_TUI_TOOLSETS", "terminal")
        toolsets = server._load_enabled_toolsets("desktop")
        assert toolsets
        assert "terminal" in toolsets
        assert "executive" not in toolsets

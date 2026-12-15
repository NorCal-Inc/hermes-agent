"""Regression (category 9, t_ae87c65e): the thin-executive profile lookup must resolve
``kanban.orchestrator_profile`` even from a profile-scoped config.

Christopher 2026-12-15 SMS Y2320: limit Erika in BOTH Desktop and gateway chat to
delegate-only tools.  The host root config (``~/.hermes/config.yaml``) carries
``kanban.orchestrator_profile: erika``; profile-scoped configs (``profiles/erika``) do
NOT inherit ``kanban.*``.  The first cut of this fix read only the active profile config,
so under erika profile scope it saw ``""`` and fell back to the literal ``"default"`` —
which capped the wrong profile and left Erika's gateway turns untouched.
"""

import types

from gateway import session_execution as se


class _Source:
    def __init__(self, profile):
        self.profile = profile


def _fake_configs(monkeypatch, active_cfg, root_cfg):
    from pathlib import Path
    import hermes_cli.config as hc
    import hermes_constants as hconst

    monkeypatch.setattr(hc, "load_config_readonly", lambda: active_cfg)
    monkeypatch.setattr(hc, "read_user_config_raw", lambda path=None: root_cfg)
    monkeypatch.setattr(hconst, "get_default_hermes_root", lambda: Path("/fake/root"))


def test_profile_scoped_config_falls_back_to_host_root_orchestrator_profile(monkeypatch):
    _fake_configs(monkeypatch, active_cfg={}, root_cfg={"kanban": {"orchestrator_profile": "erika"}})
    assert se._norcal_configured_executive_profile() == "erika"
    assert se._norcal_thin_executive_mode(_Source("erika")) is True
    assert se._norcal_thin_executive_mode(_Source("default")) is False
    assert se._norcal_thin_executive_mode(_Source("triptracker_lead")) is False


def test_active_profile_config_value_still_wins(monkeypatch):
    _fake_configs(
        monkeypatch,
        active_cfg={"kanban": {"orchestrator_profile": "ErIKa"}},
        root_cfg={"kanban": {"orchestrator_profile": "someone_else"}},
    )
    assert se._norcal_configured_executive_profile() == "erika"


def test_unset_both_scopes_falls_back_to_default(monkeypatch):
    _fake_configs(monkeypatch, active_cfg={}, root_cfg={})
    assert se._norcal_configured_executive_profile_explicit() == ""
    assert se._norcal_configured_executive_profile() == "default"
    assert se._norcal_thin_executive_mode(_Source("default")) is True
    assert se._norcal_thin_executive_mode(_Source("erika")) is False

"""Check login controls in a temporary home without changing any macOS jobs."""

import importlib.util
import plistlib
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest


@pytest.fixture
def agent(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts/service.py"
    spec = importlib.util.spec_from_file_location("service_control", script)
    control = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(control)
    root = tmp_path / "Mail & attachments"
    control.AGENT = tmp_path / "LaunchAgents" / control.AGENT.name
    control.MAILBOX = root / "mailbox"
    control.SERVICE = root / ".venv/bin/exchange-mail"
    control.original_loaded = control.loaded
    control.loaded = Mock(return_value=False)
    control.launchctl = Mock()
    control.pid = Mock(return_value=None)
    control.stop_manual = Mock()
    control.start_manual = Mock()
    return control


def test_enable_switches_to_login_agent_and_disable_is_repeatable(agent):
    agent.manage("enable")
    settings = plistlib.loads(agent.AGENT.read_bytes())
    assert settings["ProgramArguments"] == [str(agent.SERVICE), "-m", "exchange_mail"]
    assert settings["WorkingDirectory"] == str(agent.MAILBOX)
    assert settings["StandardErrorPath"] == str(agent.MAILBOX / "launchd.err")
    assert settings["RunAtLoad"] and settings["KeepAlive"]
    assert settings["Umask"] == 0o077
    assert agent.AGENT.stat().st_mode & 0o777 == 0o600
    agent.launchctl.assert_has_calls([
        call("enable", agent.TARGET), call("bootstrap", agent.DOMAIN, str(agent.AGENT))
    ])
    agent.stop_manual.assert_called_once()
    agent.loaded.return_value = True
    agent.manage("enable")
    agent.launchctl.assert_called_with("kickstart", agent.TARGET)
    agent.manage("restart")
    agent.launchctl.assert_called_with("kickstart", "-k", agent.TARGET)
    agent.loaded.side_effect = [True, True, False]
    agent.manage("stop")
    agent.loaded.side_effect = None
    agent.launchctl.assert_called_with("bootout", agent.TARGET)
    assert agent.installed()
    agent.loaded.return_value = False
    agent.manage("start")
    agent.launchctl.assert_called_with("bootstrap", agent.DOMAIN, str(agent.AGENT))
    agent.loaded.side_effect = [True, False]
    agent.manage("disable")
    agent.loaded.side_effect = None
    agent.launchctl.assert_called_with("bootout", agent.TARGET)
    assert not agent.AGENT.exists()
    agent.loaded.return_value = False
    agent.manage("disable")
    agent.manage("start")
    agent.start_manual.assert_called_once()


def test_cannot_overwrite_or_unload_another_checkout(agent):
    agent.install()
    original = agent.AGENT.read_bytes()
    agent.MAILBOX = agent.MAILBOX.parent / "another"
    for action in ("enable", "disable"):
        with pytest.raises(SystemExit, match="Another installation"):
            agent.manage(action)
    assert agent.AGENT.read_bytes() == original
    agent.launchctl.assert_not_called()
    agent.stop_manual.assert_not_called()


def test_loaded_job_is_checked_even_if_the_file_is_missing(agent, monkeypatch):
    agent.loaded = agent.original_loaded
    response = SimpleNamespace(returncode=0, stdout="program = /other/service\n", stderr="")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: response)
    with pytest.raises(SystemExit, match="Another installation"):
        agent.manage("disable")
    agent.launchctl.assert_not_called()


def test_bootstrap_failure_restores_manual_service(agent):
    agent.pid.return_value = 42
    agent.launchctl.side_effect = [None, subprocess.CalledProcessError(1, "bootstrap")]
    with pytest.raises(subprocess.CalledProcessError):
        agent.manage("enable")
    agent.stop_manual.assert_called_once()
    agent.start_manual.assert_called_once()
    assert not agent.AGENT.exists()


def test_bootout_failure_preserves_installed_settings(agent):
    agent.install()
    agent.loaded.return_value = True
    agent.launchctl.side_effect = subprocess.CalledProcessError(1, "bootout")
    with pytest.raises(subprocess.CalledProcessError):
        agent.manage("disable")
    assert agent.installed()

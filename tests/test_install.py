import os
import plistlib
import subprocess
from pathlib import Path

import pytest

from caller import config, install
from caller.config import ENV_TEMPLATE, Settings


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: h))
    monkeypatch.setattr(config, "HOME", h / ".caller")
    monkeypatch.setattr(config, "ENV_FILE", h / ".caller" / ".env")
    monkeypatch.setattr(install.shutil, "which", lambda name: "/Users/x/.local/bin/caller")
    calls: list[list[str]] = []

    def fake_run(cmd, *a, **kw):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(install.subprocess, "run", fake_run)
    return h, calls


def test_install_and_uninstall(home):
    home, calls = home
    install.install(Settings(port=8791))
    plist = home / "Library/LaunchAgents/com.caller.serve.plist"
    data = plistlib.loads(plist.read_bytes())
    assert data["ProgramArguments"] == ["/Users/x/.local/bin/caller", "serve", "--no-browser"]
    assert data["RunAtLoad"] is True and data["KeepAlive"] is True
    assert data["StandardOutPath"] == str(home / ".caller/serve.log")
    assert str(home / ".local/bin") in data["EnvironmentVariables"]["PATH"]

    app = home / "Applications/Caller.app"
    info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
    assert info["CFBundleExecutable"] == "caller-open" and info["LSUIElement"] is True
    script = app / "Contents/MacOS/caller-open"
    assert os.access(script, os.X_OK)
    assert "127.0.0.1:8791" in script.read_text() and "kickstart" in script.read_text()

    uid = os.getuid()
    assert ["launchctl", "bootstrap", f"gui/{uid}", str(plist)] in calls
    assert any(c[:2] == ["open", "-e"] for c in calls)  # template .env has missing values
    assert (home / ".caller/.env").read_text() == ENV_TEMPLATE

    (home / ".caller/.env").write_text("OPENAI_API_KEY=mine\n")
    install.install(Settings())
    assert (home / ".caller/.env").read_text() == "OPENAI_API_KEY=mine\n"  # never overwritten

    install.uninstall()
    assert not plist.exists() and not app.exists()
    assert (home / ".caller/.env").exists()


def test_env_example_matches_template():
    root = Path(__file__).resolve().parent.parent
    assert (root / ".env.example").read_text() == ENV_TEMPLATE


@pytest.fixture
def win(tmp_path, monkeypatch):
    h = tmp_path / "home"
    appdata = h / "AppData" / "Roaming"
    appdata.mkdir(parents=True)
    monkeypatch.setattr(install.sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: h))
    monkeypatch.setattr(config, "HOME", h / ".caller")
    monkeypatch.setattr(config, "ENV_FILE", h / ".caller" / ".env")
    exe = Path("C:/Users/O'Neil/.local/bin/callerw.exe")
    monkeypatch.setattr(install, "find_windowless", lambda: exe)
    monkeypatch.setattr(install, "healthy", lambda port, timeout=1.0: True)
    runs: list[list[str]] = []
    popens: list[list[str]] = []
    monkeypatch.setattr(install.subprocess, "run", lambda cmd, *a, **kw: runs.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(install.subprocess, "Popen", lambda cmd, *a, **kw: popens.append(list(cmd)))
    return h, appdata, exe, runs, popens


def test_windows_install_and_uninstall(win):
    h, appdata, exe, runs, popens = win
    install.install(Settings(port=8791))
    programs = appdata / "Microsoft/Windows/Start Menu/Programs"
    ps = [c for c in runs if c[0] == "powershell"]
    assert len(ps) == 2
    assert ps[0][:5] == ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command"]
    start, boot = ps[0][5], ps[1][5]
    quoted_exe = "'" + str(exe).replace("'", "''") + "'"
    assert f"CreateShortcut('{programs / 'Caller.lnk'}')" in start
    assert f"$s.TargetPath={quoted_exe}" in start and "$s.Arguments='open'" in start
    assert f"CreateShortcut('{programs / 'Startup' / 'Caller.lnk'}')" in boot
    assert f"$s.TargetPath={quoted_exe}" in boot and "$s.Arguments='serve --no-browser'" in boot
    assert ["notepad", str(h / ".caller/.env")] in popens  # template .env has missing values
    assert not any(c[0] == "launchctl" for c in runs)

    (h / ".caller/.env").write_text("OPENAI_API_KEY=mine\n")
    install.install(Settings())
    assert (h / ".caller/.env").read_text() == "OPENAI_API_KEY=mine\n"

    (programs / "Caller.lnk").write_text("x")
    (programs / "Startup" / "Caller.lnk").write_text("x")
    install.uninstall()
    assert not (programs / "Caller.lnk").exists() and not (programs / "Startup" / "Caller.lnk").exists()
    assert (h / ".caller/.env").exists()


def test_open_when_running(win, monkeypatch):
    _, _, _, runs, popens = win
    opened = []
    monkeypatch.setattr(install.webbrowser, "open", opened.append)
    install.open_ui(Settings(port=8791))
    assert opened == ["http://127.0.0.1:8791/"] and not popens and not runs

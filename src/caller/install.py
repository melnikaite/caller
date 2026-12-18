"""`caller install` / `uninstall` / `open`.

macOS: LaunchAgent for autostart + ~/Applications/Caller.app.
Windows: Start-menu and Startup shortcuts (.lnk) to the windowless `callerw.exe`.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

from . import config
from .config import Settings

LABEL = "com.caller.serve"


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def app_path() -> Path:
    return Path.home() / "Applications" / "Caller.app"


def find_executable() -> Path:
    found = shutil.which("caller")
    return Path(found or sys.argv[0]).resolve()


def agent_plist(exe: Path) -> dict:
    home = Path.home()
    log = str(config.HOME / "serve.log")
    path = ":".join([str(home / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
    env = {"PATH": path}
    if os.environ.get("CALLER_HOME"):
        env["CALLER_HOME"] = str(config.HOME)
    return {
        "Label": LABEL,
        "ProgramArguments": [str(exe), "serve", "--no-browser"],
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": log,
        "StandardErrorPath": log,
        "EnvironmentVariables": env,
    }


def open_script(port: int) -> str:
    return f"""#!/bin/sh
# Caller.app: start the local server if it is not running, then open the UI.
URL="http://127.0.0.1:{port}"
if ! curl -s -o /dev/null "$URL/healthz"; then
  launchctl kickstart "gui/$(id -u)/{LABEL}" >/dev/null 2>&1
  i=0
  while [ $i -lt 20 ] && ! curl -s -o /dev/null "$URL/healthz"; do
    sleep 0.5
    i=$((i + 1))
  done
fi
open "$URL/"
"""


def write_app(port: int) -> Path:
    app = app_path()
    macos = app / "Contents" / "MacOS"
    macos.mkdir(parents=True, exist_ok=True)
    info = {
        "CFBundleName": "Caller",
        "CFBundleDisplayName": "Caller",
        "CFBundleIdentifier": "com.caller.app",
        "CFBundleExecutable": "caller-open",
        "CFBundlePackageType": "APPL",
        "CFBundleVersion": "1",
        "LSUIElement": True,
    }
    (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps(info))
    script = macos / "caller-open"
    script.write_text(open_script(port))
    script.chmod(0o755)
    return app


def _launchctl(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, check=check)


def _install_macos(settings: Settings) -> None:
    config.ensure_home()  # creates ~/.caller and a template .env; never overwrites an existing one
    exe = find_executable()
    if ".venv" in exe.parts:
        print(f"warning: {exe} is inside a project .venv; `uv tool install` is the intended way (the agent breaks if the checkout moves)")

    plist = plist_path()
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_bytes(plistlib.dumps(agent_plist(exe)))
    domain = f"gui/{os.getuid()}"
    _launchctl("bootout", f"{domain}/{LABEL}")
    res = _launchctl("bootstrap", domain, str(plist))
    if res.returncode != 0:
        print(f"warning: launchctl bootstrap failed: {(res.stderr or res.stdout).strip()}")

    app = write_app(settings.port)

    missing = settings.missing()
    if missing:
        print(f"Fill in {', '.join(missing)} in {config.ENV_FILE} (opening it now), then run `caller doctor`.")
        open_env_editor()
    print(f"Autostart: on (LaunchAgent {LABEL}, log {config.HOME / 'serve.log'})")
    print(f"Shortcut:  {app} (Spotlight: \"Caller\")")
    print("Next step: " + ("fill in .env, then `caller doctor`" if missing else f"open Caller, or http://127.0.0.1:{settings.port}/"))


def _uninstall_macos() -> None:
    _launchctl("bootout", f"gui/{os.getuid()}/{LABEL}")
    plist_path().unlink(missing_ok=True)
    shutil.rmtree(app_path(), ignore_errors=True)
    print(f"Removed autostart and {app_path()}. Your data in {config.HOME} is untouched.")


# --- cross-platform -------------------------------------------------------------------------------


def is_windows() -> bool:
    return sys.platform == "win32"


def install(settings: Settings) -> None:
    (_install_windows if is_windows() else _install_macos)(settings)


def uninstall() -> None:
    (_uninstall_windows if is_windows() else _uninstall_macos)()


def open_env_editor() -> None:
    cmd = ["notepad", str(config.ENV_FILE)] if is_windows() else ["open", "-e", str(config.ENV_FILE)]
    if is_windows():
        subprocess.Popen(cmd)  # notepad blocks until closed; don't wait for it
    else:
        subprocess.run(cmd, check=False)


def healthy(port: int, timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=timeout) as r:
            return r.status == 200
    except OSError:
        return False


def find_windowless() -> Path:
    """`callerw.exe` (gui-script, no console window) next to the running executable, else on PATH."""
    for base in (Path(sys.argv[0]).resolve().parent, Path(sys.executable).resolve().parent):
        for name in ("callerw.exe", "callerw"):
            if (base / name).exists():
                return base / name
    found = shutil.which("callerw") or shutil.which("caller")
    return Path(found or sys.argv[0]).resolve()


def _spawn_serve(exe: Path) -> subprocess.Popen:
    config.HOME.mkdir(parents=True, exist_ok=True)
    log = open(config.HOME / "serve.log", "ab")
    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": log, "stderr": log}
    if is_windows():
        kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0x8) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen([str(exe), "serve", "--no-browser"], **kwargs)


def ensure_running(port: int, wait_s: float = 10.0) -> bool:
    """Start the background server if /healthz does not answer; True once it does."""
    if healthy(port):
        return True
    started = False
    if not is_windows() and plist_path().exists():
        started = _launchctl("kickstart", f"gui/{os.getuid()}/{LABEL}").returncode == 0
    if not started:
        _spawn_serve(find_windowless() if is_windows() else find_executable())
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if healthy(port):
            return True
        time.sleep(0.5)
    return False


def open_ui(settings: Settings) -> None:
    url = f"http://127.0.0.1:{settings.port}/"
    if not ensure_running(settings.port):
        print(f"warning: the server did not answer within 10 s; see {config.HOME / 'serve.log'}")
    webbrowser.open(url)


# --- Windows --------------------------------------------------------------------------------------


def _programs_dir() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs"


def start_menu_lnk() -> Path:
    return _programs_dir() / "Caller.lnk"


def startup_lnk() -> Path:
    return _programs_dir() / "Startup" / "Caller.lnk"


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def shortcut_script(lnk: Path, target: Path, arguments: str) -> str:
    return (
        f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut({_ps_quote(str(lnk))}); "
        f"$s.TargetPath={_ps_quote(str(target))}; $s.Arguments={_ps_quote(arguments)}; "
        "$s.WorkingDirectory=$env:USERPROFILE; $s.Description='Caller'; $s.Save()"
    )


def _make_shortcut(lnk: Path, target: Path, arguments: str) -> None:
    lnk.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", shortcut_script(lnk, target, arguments)]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        print(f"warning: could not create {lnk}: {(res.stderr or res.stdout).strip()}")


def _install_windows(settings: Settings) -> None:
    config.ensure_home()  # never overwrites an existing .env
    exe = find_windowless()
    if exe.stem.lower() != "callerw":
        print(f"warning: callerw.exe not found, using {exe} (a console window may show); install with `uv tool install`")
    _make_shortcut(start_menu_lnk(), exe, "open")
    _make_shortcut(startup_lnk(), exe, "serve --no-browser")

    missing = settings.missing()
    if missing:
        print(f"Fill in {', '.join(missing)} in {config.ENV_FILE} (opening it now), then run `caller doctor`.")
        open_env_editor()
    if not ensure_running(settings.port):  # so it works now, without a re-login
        print(f"warning: the server did not start yet; see {config.HOME / 'serve.log'}")
    print(f"Autostart: on ({startup_lnk()}, log {config.HOME / 'serve.log'})")
    print(f"Shortcut:  Start menu -> \"Caller\" ({start_menu_lnk()})")
    print("Next step: " + ("fill in .env, then `caller doctor`" if missing else f"open Caller, or http://127.0.0.1:{settings.port}/"))


def _uninstall_windows() -> None:
    start_menu_lnk().unlink(missing_ok=True)
    startup_lnk().unlink(missing_ok=True)
    print(f"Removed the Start-menu and Startup shortcuts. Your data in {config.HOME} is untouched.")
    print("A server that is already running stops at the next logout/reboot, or end \"callerw.exe\" in Task Manager.")

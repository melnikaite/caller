"""caller — AI phone calls on your behalf, in a language of your choice, with a live interpreter into yours."""

import argparse
import logging
import sys


def main() -> None:
    parser = argparse.ArgumentParser(prog="caller")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="start the local app and open the browser (the tunnel opens per call)")
    serve.add_argument("--no-browser", action="store_true")
    serve.add_argument("--no-tunnel", action="store_true", help=argparse.SUPPRESS)  # obsolete, accepted silently
    sub.add_parser("doctor", help="check every external dependency")
    sub.add_parser("open", help="start the background server if needed and open the UI in the browser")
    sub.add_parser("install", help="autostart at login + app shortcut (macOS: Caller.app; Windows: Start menu)")
    sub.add_parser("uninstall", help="remove the autostart and the app shortcut (keeps ~/.caller)")
    args = parser.parse_args()

    if sys.stdout is None or sys.stderr is None:
        # Windowless launch (callerw.exe / pythonw): no console streams, so log to a file instead.
        from .config import HOME

        HOME.mkdir(parents=True, exist_ok=True)
        log = open(HOME / "serve.log", "a", buffering=1, encoding="utf-8")
        sys.stdout = sys.stdout or log
        sys.stderr = sys.stderr or log
    logging.basicConfig(
        level=logging.WARNING if args.cmd == "doctor" else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("twilio.http_client").setLevel(logging.WARNING)  # logs every request with headers
    from .config import load_settings

    settings = load_settings()

    if args.cmd == "doctor":
        from .doctor import run_checks

        checks = run_checks(settings)
        for c in checks:
            print(f"{'✔' if c.ok else '✘'} {c.name:<16} {c.detail}")
        sys.exit(0 if all(c.ok for c in checks) else 1)

    if args.cmd == "serve":
        from .server import serve

        serve(settings, browser=not args.no_browser)

    if args.cmd == "open":
        from .install import open_ui

        open_ui(settings)

    if args.cmd == "install":
        from .install import install

        install(settings)

    if args.cmd == "uninstall":
        from .install import uninstall

        uninstall()

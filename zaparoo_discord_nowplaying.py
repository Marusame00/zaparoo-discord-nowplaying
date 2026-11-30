#!/usr/bin/env python3
"""
Shows the MiSTer game you are playing as your Discord Rich Presence status.

  Discord status:  Playing <Application name>
                   <details>   e.g. Playstation · Final Fantasy Viii
                   <state>     e.g. on MiSTer

Data source: Zaparoo Core's local HTTP API on the MiSTer (default port 7497).
Output goes to the local Discord desktop app over its IPC named pipe. No channel,
webhook, or bot is involved. The Discord desktop app must be running on this PC.

This is the console version. For a tray icon with an on/off toggle and a settings
dialog, run tray_app.py instead (or the packaged .exe).
"""

import sys
import time

import zaparoo_core

if sys.stdout and sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def main():
    config = zaparoo_core.load_config()
    if not config.get("zaparoo_host"):
        sys.exit("Missing zaparoo_host (config.json or ZAPAROO_HOST env var)")

    def on_event(kind, text):
        if kind == "playing":
            print("[status] %s" % text, flush=True)
        elif kind == "idle":
            print("[status] cleared", flush=True)
        else:
            print(
                "[retry] %s; retrying in %ds" % (text, zaparoo_core.RECONNECT_DELAY_SECONDS),
                flush=True,
            )

    engine = zaparoo_core.Engine(config, on_event)
    engine.start()
    print("[discord] starting", flush=True)
    try:
        while engine._thread and engine._thread.is_alive():
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nStopping.", flush=True)
    finally:
        engine.stop()


if __name__ == "__main__":
    main()

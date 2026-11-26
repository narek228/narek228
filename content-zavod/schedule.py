#!/usr/bin/env python3
"""Расписание: запуск zavod.py каждые 20 минут. install — включить, uninstall — выключить."""
import subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CMD = [sys.executable, str(HERE / "zavod.py")]
LABEL = "content-zavod"
PLIST = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"


def mac(action):
    if action == "install":
        args = "".join(f"<string>{a}</string>" for a in CMD)
        PLIST.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>{LABEL}</string>
<key>ProgramArguments</key><array>{args}</array>
<key>WorkingDirectory</key><string>{HERE}</string>
<key>StartInterval</key><integer>1200</integer>
<key>EnvironmentVariables</key><dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string></dict>
<key>StandardOutPath</key><string>{HERE}/zavod.log</string>
<key>StandardErrorPath</key><string>{HERE}/zavod.log</string>
</dict></plist>""")
        subprocess.run(["launchctl", "load", str(PLIST)])
        print("Включено. Выключить: python3 schedule.py uninstall")
    else:
        subprocess.run(["launchctl", "unload", str(PLIST)])
        PLIST.unlink(missing_ok=True)
        print("Выключено.")


def windows(action):
    if action == "install":
        subprocess.run(["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", "20", "/TN", LABEL,
                        "/TR", " ".join(f'"{a}"' for a in CMD)])
        print("Включено. Выключить: python schedule.py uninstall")
    else:
        subprocess.run(["schtasks", "/Delete", "/F", "/TN", LABEL])


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    if action not in ("install", "uninstall"):
        sys.exit("python3 schedule.py install|uninstall")
    if sys.platform == "darwin":
        mac(action)
    elif sys.platform == "win32":
        windows(action)
    else:
        print(f"Linux: crontab -e и строка:\n*/20 * * * * cd {HERE} && {' '.join(CMD)} >> zavod.log 2>&1")

"""Preview only. All backends share the same interpreter, vault and model arguments."""
from __future__ import annotations

import subprocess
import sys
from xml.etree import ElementTree as ET

from memcore.ops import launchd


def _quote(value):
    if any(c in value for c in "\n\r\0"):
        raise ValueError("invalid unit argument")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def _service(role, spec):
    argv = " ".join(_quote(arg).replace("$", "$$") for arg in spec["ProgramArguments"])
    env = [f"Environment={_quote(k + '=' + v)}" for k, v in spec["EnvironmentVariables"].items()]
    lines = ["[Unit]", f"Description=MemCore {role}", "", "[Service]", *env, f"ExecStart={argv}"]
    if role == "daemon":
        lines += ["Restart=always", "RestartSec=5", "", "[Install]", "WantedBy=default.target"]
    else:
        lines += ["Type=oneshot"]
    return "\n".join(lines) + "\n"


_TIMER = """[Unit]
Description=MemCore nightly and missed-run checks

[Timer]
OnCalendar=*-*-* 23:30:00
OnUnitActiveSec=1h
Persistent=true
Unit=memcore-nightly.service

[Install]
WantedBy=timers.target
"""


def _task(role, spec):
    task = ET.Element("Task", version="1.2", xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task")
    triggers = ET.SubElement(task, "Triggers")
    if role == "daemon":
        ET.SubElement(triggers, "LogonTrigger")
    else:
        daily = ET.SubElement(triggers, "CalendarTrigger")
        repeat = ET.SubElement(daily, "Repetition")
        ET.SubElement(repeat, "Interval").text = "PT1H"
        ET.SubElement(repeat, "Duration").text = "P1D"
        ET.SubElement(daily, "StartBoundary").text = "2000-01-01T23:30:00"
        ET.SubElement(ET.SubElement(daily, "ScheduleByDay"), "DaysInterval").text = "1"
    user = ET.SubElement(ET.SubElement(task, "Principals"), "Principal", id="User")
    ET.SubElement(user, "LogonType").text = "InteractiveToken"
    ET.SubElement(user, "RunLevel").text = "LeastPrivilege"
    settings = ET.SubElement(task, "Settings")
    for name, val in (("MultipleInstancesPolicy", "IgnoreNew"), ("DisallowStartIfOnBatteries", "false"),
                      ("StopIfGoingOnBatteries", "false"), ("StartWhenAvailable", "true"),
                      ("ExecutionTimeLimit", "PT0S")):
        ET.SubElement(settings, name).text = val
    if role == "daemon":
        restart = ET.SubElement(settings, "RestartOnFailure")
        ET.SubElement(restart, "Interval").text = "PT1M"
        ET.SubElement(restart, "Count").text = "3"
    action = ET.SubElement(ET.SubElement(task, "Actions", Context="User"), "Exec")
    exe, *args = spec["ProgramArguments"]
    src = spec["EnvironmentVariables"].get("PYTHONPATH")
    if src:
        # Task Scheduler has no per-action environment. Keep paths out of executable code.
        bootstrap = ("import runpy,sys;sys.path.insert(0,sys.argv.pop(1));"
                     "runpy.run_module('memcore.cli',run_name='__main__',alter_sys=True)")
        args = ["-B", "-c", bootstrap, src, *args[args.index("memcore.cli") + 1:]]
    ET.SubElement(action, "Command").text = exe
    ET.SubElement(action, "Arguments").text = subprocess.list2cmdline(args)
    ET.SubElement(action, "WorkingDirectory").text = spec["WorkingDirectory"]
    ET.indent(task)
    return ET.tostring(task, encoding="unicode") + "\n"


def scheduler_templates(vault_dir, *, platform="auto", target="all", installed: bool | None = None,
                        python_bin=None, model_dir=None, interval_sec=3600) -> dict[str, str]:
    if platform == "auto":
        platform = {"darwin": "macos", "win32": "windows"}.get(sys.platform, sys.platform)
    if platform not in ("macos", "linux", "windows") or target not in ("all", "daemon", "nightly"):
        raise ValueError("unsupported scheduler platform or target")
    files = {}
    for role in ("nightly", "daemon"):
        if target not in ("all", role):
            continue
        if role == "nightly":
            spec = launchd.build_nightly_plist(vault_dir, python_bin, interval_sec=interval_sec, installed=installed)
        else:
            spec = launchd.build_daemon_plist(vault_dir, python_bin, model_dir, installed=installed)
        if platform == "linux":
            files[f"memcore-{role}.service"] = _service(role, spec)
            if role == "nightly":
                files["memcore-nightly.timer"] = _TIMER
        elif platform == "windows":
            files[f"memcore-{role}.xml"] = _task(role, spec)
        else:
            files[spec["Label"] + ".plist"] = launchd.plist_to_xml(spec)
    return files


def render_scheduler(vault_dir, **options) -> str:
    if options.get("platform") == "macos" or (options.get("platform", "auto") == "auto" and sys.platform == "darwin"):
        return launchd.render_launchd_plists(vault_dir, **{k: v for k, v in options.items() if k != "platform"})
    blocks = []
    for name, body in scheduler_templates(vault_dir, **options).items():
        if name.endswith(".xml"):
            header = f'<!-- schtasks /Create /TN "{name[:-4]}" /XML "{name}" -->'
        else:
            header = f"# {name} (systemd --user)"
        blocks.append(f"{header}\n{body}")
    return "\n".join(blocks)

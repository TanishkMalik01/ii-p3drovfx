#!/usr/bin/env python3
"""Update the lock-screen listener timeout in hypridle.conf and restart hypridle if active."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DISABLED_PREFIX = "# [ii-disabled] "
DISABLED_LINE_RE = re.compile(r"^([ \t]*)#(?:\s*\[ii-disabled\]\s?| ?)(.*)$")
LISTENER_START_RE = re.compile(r"^\s*listener\s*\{(?:\s*(?:#.*)?)?$")
TIMEOUT_LINE_RE = re.compile(r"^([ \t]*timeout\s*=\s*)(\d+)([ \t]*(?:#.*)?)(\r?\n?)\Z")
AUTO_COMMENT_RE = re.compile(r"^#\s*(?:\d+\s*(?:hours?|hrs?|h|mins?|minutes?|m|secs?|seconds?|s)\s*)+$", re.IGNORECASE)
ON_TIMEOUT_LOCK_RE = re.compile(
    r"^\s*on-timeout\s*=\s*.*(?:\bloginctl\s+lock-session\b|\$lock_cmd\b|\bhyprlock\b)"
)


def default_hypridle_path() -> Path:
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg_config).expanduser() if xdg_config else Path.home() / ".config"
    return base / "hypr" / "hypridle.conf"


def format_duration_comment(seconds: int) -> str:
    if seconds <= 0:
        return "disabled"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        mins = seconds // 60
        return f"{mins}min" if mins == 1 else f"{mins}mins"
    if seconds < 60:
        return f"{seconds}s"
    mins, rem = divmod(seconds, 60)
    if mins >= 60:
        hours, mins = divmod(mins, 60)
        return f"{hours}h{mins}m{rem}s" if rem else f"{hours}h{mins}m"
    return f"{mins}m{rem}s"


def _strip_comment_for_scan(line: str) -> str:
    return line.split("#", 1)[0]


def _brace_delta(code: str) -> int:
    return code.count("{") - code.count("}")


def _find_active_lock_listener(lines: list[str]) -> tuple[int, int] | None:
    i = 0
    depth = 0
    while i < len(lines):
        code = _strip_comment_for_scan(lines[i])
        if depth == 0 and LISTENER_START_RE.match(lines[i]):
            block_depth = _brace_delta(code)
            j = i + 1
            while j < len(lines) and block_depth > 0:
                block_depth += _brace_delta(_strip_comment_for_scan(lines[j]))
                j += 1
            end_idx = j - 1
            if any(ON_TIMEOUT_LOCK_RE.match(_strip_comment_for_scan(lines[k])) for k in range(i + 1, end_idx + 1)):
                return (i, end_idx)
            depth = max(0, block_depth)
            i = j
            continue
        depth = max(0, depth + _brace_delta(code))
        i += 1
    return None


def _uncomment_line(line: str) -> str:
    newline = "\n" if line.endswith("\n") else ""
    body = line[:-1] if newline else line
    if body.startswith(DISABLED_PREFIX):
        return body[len(DISABLED_PREFIX):] + newline
    match = DISABLED_LINE_RE.match(body)
    if match:
        return f"{match.group(1)}{match.group(2)}{newline}"
    return line


def _find_disabled_lock_listener(lines: list[str]) -> tuple[int, int] | None:
    i = 0
    while i < len(lines):
        if DISABLED_LINE_RE.match(lines[i].rstrip("\r\n")):
            candidate = _uncomment_line(lines[i])
            if LISTENER_START_RE.match(candidate):
                block_depth = _brace_delta(_strip_comment_for_scan(candidate))
                j = i + 1
                uncommented = [candidate]
                while j < len(lines) and block_depth > 0:
                    raw = lines[j].rstrip("\r\n")
                    if not DISABLED_LINE_RE.match(raw):
                        break
                    unc = _uncomment_line(lines[j])
                    uncommented.append(unc)
                    block_depth += _brace_delta(_strip_comment_for_scan(unc))
                    j += 1
                if block_depth == 0 and any(
                    ON_TIMEOUT_LOCK_RE.match(_strip_comment_for_scan(item)) for item in uncommented[1:]
                ):
                    return (i, j - 1)
                i = j
                continue
        i += 1
    return None


def _extract_timeout(block_lines: list[str]) -> int | None:
    for line in block_lines:
        match = TIMEOUT_LINE_RE.match(line)
        if match:
            return int(match.group(2))
    return None


def read_lock_timeout(text: str) -> int | None:
    """Return active lock timeout in seconds, 0 if lock listener is commented/disabled, or None if absent."""
    lines = text.splitlines(keepends=True)
    active = _find_active_lock_listener(lines)
    if active is not None:
        return _extract_timeout(lines[active[0] : active[1] + 1])
    disabled = _find_disabled_lock_listener(lines)
    if disabled is not None:
        return 0
    return None


def _format_timeout_line(prefix: str, timeout_sec: int, suffix: str, newline: str) -> str:
    stripped_suffix = suffix.strip()
    if not stripped_suffix or AUTO_COMMENT_RE.match(stripped_suffix):
        comment = f" # {format_duration_comment(timeout_sec)}"
    else:
        comment = f" {stripped_suffix}"
    return f"{prefix}{timeout_sec}{comment}{newline}"


def _update_block_timeout(block_lines: list[str], timeout_sec: int) -> list[str]:
    updated = list(block_lines)
    for idx, line in enumerate(updated):
        match = TIMEOUT_LINE_RE.match(line)
        if match:
            updated[idx] = _format_timeout_line(
                match.group(1), timeout_sec, match.group(3), match.group(4)
            )
            return updated

    newline = "\n" if updated and updated[0].endswith("\n") else ("\n" if len(updated) > 1 else "")
    updated.insert(1, f"    timeout = {timeout_sec} # {format_duration_comment(timeout_sec)}{newline}")
    return updated


def apply_lock_timeout_text(text: str, timeout_sec: int) -> tuple[str, bool]:
    """Return (new_text, changed) after setting hypridle lock timeout in seconds (0 = disable)."""
    if timeout_sec < 0:
        raise ValueError(f"timeout_sec must be >= 0, got {timeout_sec}")

    lines = text.splitlines(keepends=True)
    active = _find_active_lock_listener(lines)

    if timeout_sec == 0:
        if active is None:
            return (text, False)
        start, end = active
        disabled_block = []
        for line in lines[start : end + 1]:
            newline = "\n" if line.endswith("\n") else ""
            body = line[:-1] if newline else line
            disabled_block.append(f"{DISABLED_PREFIX}{body}{newline}")
        new_lines = lines[:start] + disabled_block + lines[end + 1 :]
        return ("".join(new_lines), True)

    if active is not None:
        start, end = active
        block = lines[start : end + 1]
        if _extract_timeout(block) == timeout_sec:
            return (text, False)
        new_block = _update_block_timeout(block, timeout_sec)
        new_text = "".join(lines[:start] + new_block + lines[end + 1 :])
        return (new_text, new_text != text)

    disabled = _find_disabled_lock_listener(lines)
    if disabled is not None:
        start, end = disabled
        restored = [_uncomment_line(line) for line in lines[start : end + 1]]
        if _extract_timeout(restored) != timeout_sec:
            restored = _update_block_timeout(restored, timeout_sec)
        new_text = "".join(lines[:start] + restored + lines[end + 1 :])
        return (new_text, new_text != text)

    prefix = ""
    if text and not text.endswith("\n"):
        prefix = "\n\n"
    elif text and not text.endswith("\n\n"):
        prefix = "\n"
    appended = (
        f"{prefix}listener {{\n"
        f"    timeout = {timeout_sec} # {format_duration_comment(timeout_sec)}\n"
        f"    on-timeout = loginctl lock-session\n"
        f"}}\n"
    )
    return (text + appended, True)


def write_text_atomic(path: Path, content: str) -> None:
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _hypridle_pids() -> list[int]:
    proc = subprocess.run(
        ["pgrep", "-u", str(os.getuid()), "-x", "hypridle"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    pids: list[int] = []
    for token in proc.stdout.split():
        try:
            pids.append(int(token))
        except ValueError:
            pass
    return pids


def restart_hypridle_if_active() -> str:
    """Restart running hypridle daemon without spawning duplicates. Returns action label."""
    if shutil.which("systemctl"):
        active = subprocess.run(
            ["systemctl", "--user", "-q", "is-active", "hypridle.service"],
            check=False,
        )
        enabled = subprocess.run(
            ["systemctl", "--user", "-q", "is-enabled", "hypridle.service"],
            check=False,
        )
        if active.returncode == 0 or enabled.returncode == 0:
            res = subprocess.run(
                ["systemctl", "--user", "restart", "hypridle.service"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            return "restarted-systemd" if res.returncode == 0 else "systemd-restart-failed"

    pids = _hypridle_pids()
    if not pids:
        return "not-running"
    if not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return "skipped-no-hyprland"

    subprocess.run(
        ["pkill", "-u", str(os.getuid()), "-x", "hypridle"],
        check=False,
    )
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        if not _hypridle_pids():
            break
        time.sleep(0.05)
    if _hypridle_pids():
        subprocess.run(
            ["pkill", "-KILL", "-u", str(os.getuid()), "-x", "hypridle"],
            check=False,
        )
        kill_deadline = time.monotonic() + 0.5
        while time.monotonic() < kill_deadline:
            if not _hypridle_pids():
                break
            time.sleep(0.05)

    if shutil.which("hyprctl"):
        dispatched = subprocess.run(
            ["hyprctl", "dispatch", "exec", "hypridle"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        if dispatched.returncode == 0:
            return "restarted-hyprctl"

    subprocess.Popen(
        ["hypridle"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return "restarted-popen"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Update lock timeout in hypridle.conf")
    parser.add_argument("timeout", nargs="?", type=int, help="Lock timeout in seconds (0 disables auto-lock)")
    parser.add_argument("--config", type=Path, default=default_hypridle_path(), help="Path to hypridle.conf")
    parser.add_argument("--read", action="store_true", help="Print the current lock timeout in seconds and exit")
    parser.add_argument("--no-restart", action="store_true", help="Update file without restarting hypridle")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    config_path = args.config.expanduser()
    if not config_path.is_file():
        msg = f"hypridle config not found: {config_path}"
        if args.json:
            print(json.dumps({"ok": False, "error": msg}))
        else:
            print(msg, file=sys.stderr)
        return 1

    original = config_path.read_text(encoding="utf-8")

    if args.read:
        current = read_lock_timeout(original)
        if args.json:
            print(json.dumps({"ok": True, "timeout": current, "config": str(config_path)}))
        else:
            print(-1 if current is None else current)
        return 0

    if args.timeout is None or args.timeout < 0:
        parser.error("timeout must be an integer >= 0 unless --read is given")

    updated, changed = apply_lock_timeout_text(original, args.timeout)
    if changed:
        write_text_atomic(config_path, updated)

    restart_status = "unchanged"
    if changed and not args.no_restart:
        restart_status = restart_hypridle_if_active()

    if args.json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "changed": changed,
                    "timeout": args.timeout,
                    "config": str(config_path),
                    "restart": restart_status,
                }
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

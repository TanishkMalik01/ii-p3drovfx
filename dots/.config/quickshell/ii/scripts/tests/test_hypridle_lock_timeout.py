#!/usr/bin/env python3
"""Unit tests for scripts/hyprland/update_hypridle_lock_timeout.py."""

import importlib.util
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "hyprland" / "update_hypridle_lock_timeout.py"
SPEC = importlib.util.spec_from_file_location("update_hypridle_lock_timeout", SCRIPT_PATH)
MOD = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MOD)


STOCK_HYPRIDLE = """$lock_cmd = hyprctl dispatch 'hl.dsp.global("quickshell:lock")' & pidof qs quickshell hyprlock || hyprlock
# $lock_cmd = pidof hyprlock || hyprlock
$suspend_cmd = systemctl suspend || loginctl suspend

general {
    lock_cmd = $lock_cmd
    before_sleep_cmd = qs ipc -c ii call lock sleep || loginctl lock-session
    after_sleep_cmd = hyprctl dispatch 'hl.dsp.global("quickshell:lockFocus")'
    inhibit_sleep = 3
}

listener {
    timeout = 120 # 2mins
    on-timeout = qs ipc -c ii call idleDim dim
    on-resume = qs ipc -c ii call idleDim restore
}

listener {
    timeout = 300 # 5mins
    on-timeout = loginctl lock-session
}

listener {
    timeout = 600 # 10mins
    on-timeout = hyprctl dispatch 'hl.dsp.global("quickshell:dpms" / "disable")'
}

listener {
    timeout = 900 # 15mins
    on-timeout = $suspend_cmd
}
"""


class HypridleLockTimeoutTests(unittest.TestCase):
    def test_update_stock_config_preserves_other_listeners(self):
        updated, changed = MOD.apply_lock_timeout_text(STOCK_HYPRIDLE, 600)
        self.assertTrue(changed)
        self.assertEqual(MOD.read_lock_timeout(updated), 600)
        self.assertIn("timeout = 120 # 2mins", updated)
        self.assertIn("timeout = 600 # 10mins\n    on-timeout = loginctl lock-session", updated)
        self.assertIn("timeout = 900 # 15mins", updated)
        self.assertIn("before_sleep_cmd = qs ipc -c ii call lock sleep || loginctl lock-session", updated)

    def test_subminute_and_mixed_durations_format_cleanly(self):
        for seconds, comment in [(45, "45s"), (60, "1min"), (90, "1m30s"), (3600, "1h")]:
            with self.subTest(seconds=seconds):
                updated, changed = MOD.apply_lock_timeout_text(STOCK_HYPRIDLE, seconds)
                self.assertTrue(changed)
                self.assertIn(f"timeout = {seconds} # {comment}", updated)
                self.assertEqual(MOD.read_lock_timeout(updated), seconds)

    def test_idempotent_when_unchanged_and_preserves_custom_comment(self):
        custom = STOCK_HYPRIDLE.replace("timeout = 300 # 5mins", "timeout = 300 # keep custom note")
        updated, changed = MOD.apply_lock_timeout_text(custom, 300)
        self.assertFalse(changed)
        self.assertEqual(updated, custom)

        updated2, changed2 = MOD.apply_lock_timeout_text(custom, 180)
        self.assertTrue(changed2)
        self.assertIn("timeout = 180 # keep custom note", updated2)

    def test_disable_and_restore_roundtrips_exactly(self):
        disabled, changed = MOD.apply_lock_timeout_text(STOCK_HYPRIDLE, 0)
        self.assertTrue(changed)
        self.assertEqual(MOD.read_lock_timeout(disabled), 0)
        self.assertIn("# [ii-disabled] listener {", disabled)
        self.assertIn("timeout = 120 # 2mins", disabled)
        self.assertIn("timeout = 600 # 10mins", disabled)

        again, changed_again = MOD.apply_lock_timeout_text(disabled, 0)
        self.assertFalse(changed_again)
        self.assertEqual(again, disabled)

        restored, changed_back = MOD.apply_lock_timeout_text(disabled, 300)
        self.assertTrue(changed_back)
        self.assertEqual(restored, STOCK_HYPRIDLE)

    def test_reenables_manually_commented_listener(self):
        manual = """general {
    lock_cmd = $lock_cmd
}

# listener {
#     timeout = 300 # 5mins
#     on-timeout = loginctl lock-session
# }
"""
        self.assertEqual(MOD.read_lock_timeout(manual), 0)
        updated, changed = MOD.apply_lock_timeout_text(manual, 120)
        self.assertTrue(changed)
        self.assertEqual(MOD.read_lock_timeout(updated), 120)
        self.assertIn("listener {\n    timeout = 120 # 2mins\n    on-timeout = loginctl lock-session\n}", updated)

    def test_appends_lock_listener_if_missing(self):
        without_lock = """listener {
    timeout = 120 # 2mins
    on-timeout = qs ipc -c ii call idleDim dim
}
"""
        self.assertIsNone(MOD.read_lock_timeout(without_lock))
        unchanged, did_change = MOD.apply_lock_timeout_text(without_lock, 0)
        self.assertFalse(did_change)
        self.assertEqual(unchanged, without_lock)

        updated, changed = MOD.apply_lock_timeout_text(without_lock, 240)
        self.assertTrue(changed)
        self.assertEqual(MOD.read_lock_timeout(updated), 240)
        self.assertIn("timeout = 240 # 4mins", updated)
        self.assertIn("on-timeout = loginctl lock-session", updated)

    def test_cli_atomic_write_permissions_and_restart_dispatch(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            conf = Path(tmpdir) / "hypridle.conf"
            conf.write_text(STOCK_HYPRIDLE, encoding="utf-8")
            os.chmod(conf, 0o600)

            with mock.patch.object(MOD, "restart_hypridle_if_active", return_value="restarted-hyprctl") as restart_mock:
                buf = []
                with mock.patch("sys.stdout") as fake_out:
                    fake_out.write.side_effect = buf.append
                    rc = MOD.main(["900", "--config", str(conf), "--json"])
                self.assertEqual(rc, 0)
                restart_mock.assert_called_once()
                payload = json.loads("".join(buf))
                self.assertTrue(payload["changed"])
                self.assertEqual(payload["timeout"], 900)
                self.assertEqual(payload["restart"], "restarted-hyprctl")
                self.assertEqual(stat.S_IMODE(conf.stat().st_mode), 0o600)

            # Second run with same timeout is a no-op and must not restart hypridle.
            with mock.patch.object(MOD, "restart_hypridle_if_active") as restart_mock:
                rc2 = MOD.main(["900", "--config", str(conf)])
                self.assertEqual(rc2, 0)
                restart_mock.assert_not_called()

    def test_missing_config_returns_nonzero(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            missing = Path(tmpdir) / "missing.conf"
            with mock.patch("sys.stderr"):
                rc = MOD.main(["300", "--config", str(missing)])
            self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()

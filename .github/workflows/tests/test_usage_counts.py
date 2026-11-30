#!/usr/bin/env python3
"""Offline regression checks for the usage reporter in run.sh."""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
BASH = shutil.which("bash")
MACOS = sys.platform == "darwin"
CPU_AMD64 = "cu-v1-whisperlive-deploy-cpu-amd64"
UPGRADE = "cu-v1-whisperlive-upgrade-cpu-amd64"

MOCKS = r'''
uname() { printf '%s\n' "$TEST_ARCH"; }
date() { [ "$1" = +%s ] && printf '%s\n' "$TEST_NOW"; }
fetch_usage_asset() {
  if ( : <&9 ) 2>/dev/null; then
    printf 'lock descriptor leaked\n' >> "$TEST_NETWORK"
    return 99
  fi
  printf '%s\n' "$1" >> "$TEST_EVENTS"
  if [ -n "$TEST_LEGACY_WRITE" ]; then
    printf '%s\n' "$TEST_LEGACY_WRITE" > "$USAGE_STATE_DIR/whisperlive.version"
  fi
  return "$TEST_FETCH_STATUS"
}
mv() {
  [ "$4" != "$TEST_FAIL_WRITE" ] || return 1
  if [ "$TEST_MACOS" = 1 ]; then
    [ "$#" = 4 ] && [ "$1" = "-fT" ] && [ "$2" = "--" ] || return 1
    "$TEST_PYTHON" -c 'import os, sys; os.replace(*sys.argv[1:])' "$3" "$4"
  else
    command mv "$@"
  fi
}
if [ "$TEST_MACOS" = 1 ]; then
  # Exercise the same lock on macOS, where the flock command is absent.
  flock() {
    [ "$#" = 2 ] && [ "$1" = "-n" ] || return 1
    "$TEST_PYTHON" -c 'import fcntl, sys; fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX | fcntl.LOCK_NB)' "$2"
  }
fi
rm() {
  if [ "$TEST_KEEP_PENDING" = 1 ] && [ "$*" = "-f -- whisperlive.pending" ]; then
    return 1
  fi
  command rm "$@"
}
curl() { printf 'curl\n' >> "$TEST_NETWORK"; return 99; }
wget() { printf 'wget\n' >> "$TEST_NETWORK"; return 99; }
'''


class UsageCountsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if BASH is None:
            raise AssertionError("Bash is required for the usage reporter checks")
        source = (ROOT / "run.sh").read_text(encoding="utf-8")
        match = re.search(r"(?ms)^usage_arch\(\) \{\n.*?^report_usage_counts\(\) \{\n.*?^\}$", source)
        if match is None or not re.search(r"^report_usage_counts[ \t]*$", source, re.MULTILINE):
            raise AssertionError("Cannot find the usage reporter and its startup hook")
        cls.functions = match.group()

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="whisperlive-usage-test-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state_dir = self.root / "data/.whisperlive-usage"
        self.state_dir.parent.mkdir()
        self.marker = self.state_dir / "whisperlive.version"
        self.pending = self.state_dir / "whisperlive.pending"
        self.events = self.root / "events"
        self.network = self.root / "unexpected-network"

    def previous(self, version: str) -> None:
        self.state_dir.mkdir(exist_ok=True)
        self.marker.write_text(version + "\n", encoding="utf-8")

    def populate(self) -> None:
        (self.state_dir.parent / "app-data").touch()

    def start(self, *, now=2_000_000, architecture="x86_64", flavor="latest", build="new",
              mounted=True, opt_out="0", status=0, keep_pending=False, legacy_write="", fail_write="") -> list[str]:
        self.events.unlink(missing_ok=True)
        # Omit inherited opt-outs, credentials, BASH_ENV, and build variables.
        env = {
            "PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C",
            "USAGE_STATE_DIR": str(self.state_dir), "TEST_EVENTS": str(self.events),
            "TEST_NETWORK": str(self.network), "TEST_ARCH": architecture,
            "IMAGE_FLAVOR": flavor, "IMAGE_VER": build,
            "WHISPERLIVE_DISABLE_USAGE_COUNTS": opt_out, "TEST_FETCH_STATUS": str(status),
            "TEST_NOW": str(now), "TEST_KEEP_PENDING": "1" if keep_pending else "0",
            "TEST_LEGACY_WRITE": legacy_write, "TEST_FAIL_WRITE": fail_write,
            "TEST_MACOS": "1" if MACOS else "0", "TEST_PYTHON": sys.executable,
        }
        existing = any(self.state_dir.parent.iterdir())
        program = (
            "set -euo pipefail\n" + self.functions + "\n" + MOCKS
            + f"\ndata_existing={'true' if existing else 'false'}\n"
            + f"data_mounted={'true' if mounted else 'false'}\n"
            + "report_usage_counts\nprintf 'startup continues\\n'\n"
        )
        result = subprocess.run([BASH, "--noprofile", "--norc", "-c", program], cwd=self.root,
                                env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "startup continues\n")
        self.assertEqual(result.stderr, "")
        self.assertFalse(self.network.exists(), "Reporter attempted an unmocked network command")
        self.assertEqual(list(self.state_dir.glob(".usage.*")), [], "Temporary state files were left behind")
        return self.events.read_text(encoding="utf-8").splitlines() if self.events.exists() else []

    def test_fresh_cpu_amd64_then_same_build(self) -> None:
        self.assertEqual(self.start(), [CPU_AMD64])
        self.assertEqual(self.marker.read_text(), "latest-new\n")
        self.assertEqual(self.marker.stat().st_mode & 0o777, 0o644)
        self.assertEqual(self.start(architecture="amd64"), [])
        self.assertFalse(self.pending.exists())

    def test_fresh_cpu_arm64(self) -> None:
        self.assertEqual(self.start(architecture="aarch64"), ["cu-v1-whisperlive-deploy-cpu-arm64"])

    def test_fresh_cuda(self) -> None:
        self.assertEqual(self.start(flavor="cuda"), ["cu-v1-whisperlive-deploy-cuda-amd64"])

    def test_legacy_populated_volume_first_report_is_upgrade(self) -> None:
        self.populate()
        self.assertEqual(self.start(), [UPGRADE])

    def test_failed_deploy_keeps_its_original_asset_after_long_gap(self) -> None:
        self.assertEqual(self.start(status=1), [CPU_AMD64])
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.pending.stat().st_mode & 0o777, 0o600)
        self.populate()
        self.assertEqual(self.start(now=2_000_899), [])
        self.assertEqual(self.start(now=6_000_000, architecture="arm64"), [CPU_AMD64])
        self.assertEqual(self.marker.read_text(), "latest-new\n")
        self.assertFalse(self.pending.exists())

    def test_failed_upgrade_preserves_previous_marker_and_retries(self) -> None:
        self.previous("latest-old")
        self.assertEqual(self.start(status=1), [UPGRADE])
        self.assertEqual(self.marker.read_text(), "latest-old\n")
        self.assertEqual(self.start(now=2_000_900), [UPGRADE])
        self.assertEqual(self.marker.read_text(), "latest-new\n")
        self.assertEqual(self.start(now=2_001_800), [])

    def test_old_report_success_acknowledges_only_old_build(self) -> None:
        self.start(status=1)
        self.assertEqual(self.start(now=2_000_900, flavor="cuda", build="next"), [CPU_AMD64])
        self.assertEqual(self.marker.read_text(), "latest-new\n")
        self.assertEqual(self.start(now=2_000_901, flavor="cuda", build="next"),
                         ["cu-v1-whisperlive-upgrade-cuda-amd64"])

    def test_failed_retry_can_be_replaced_and_carries_over_cooldown(self) -> None:
        self.start(status=1)
        self.assertEqual(self.start(now=2_000_899, build="next"), [])
        self.assertEqual(self.start(now=2_000_900, build="next", status=1), [CPU_AMD64])
        self.assertEqual(self.start(now=2_000_901, build="next"), [])
        self.assertEqual(self.start(now=2_001_800, build="next"), [UPGRADE])
        self.assertEqual(self.marker.read_text(), "latest-next\n")

    def test_old_acknowledged_build_does_not_replace_pending_upgrade(self) -> None:
        self.previous("latest-old")
        self.start(status=1)
        self.assertEqual(self.start(now=2_000_900, build="old", status=1), [UPGRADE])
        self.assertEqual(self.start(now=2_001_800, build="new"), [UPGRADE])
        self.assertEqual(self.marker.read_text(), "latest-new\n")

    def test_legacy_marker_change_invalidates_pending(self) -> None:
        self.start(status=1)
        self.previous("latest-rollback")
        self.assertEqual(self.start(build="rollback"), [])
        self.assertFalse(self.pending.exists())

    def test_legacy_marker_change_during_request_is_preserved(self) -> None:
        self.assertEqual(self.start(legacy_write="latest-rollback"), [CPU_AMD64])
        self.assertEqual(self.marker.read_text(), "latest-rollback\n")
        self.assertEqual(self.start(build="rollback"), [])
        self.assertFalse(self.pending.exists())

    def test_saved_acknowledgment_survives_interrupted_pending_cleanup(self) -> None:
        self.assertEqual(self.start(keep_pending=True), [CPU_AMD64])
        self.assertTrue(self.pending.exists())
        self.assertEqual(self.start(now=2_000_900), [])
        self.assertFalse(self.pending.exists())

    def test_clock_rollback_rebases_cooldown(self) -> None:
        self.start(status=1)
        self.assertEqual(self.start(now=1_000_000), [])
        self.assertEqual(self.start(now=1_000_899), [])
        self.assertEqual(self.start(now=1_000_900), [CPU_AMD64])

    def test_opt_out_discards_pending_and_preserves_previous_marker(self) -> None:
        self.previous("latest-old")
        self.start(status=1)
        self.assertEqual(self.start(now=2_000_900, opt_out="1"), [])
        self.assertFalse(self.pending.exists())
        self.assertEqual(self.marker.read_text(), "latest-old\n")
        self.assertEqual(self.start(now=2_000_901), [UPGRADE])

    def test_opt_out_and_unmounted_data_create_no_state(self) -> None:
        self.assertEqual(self.start(opt_out="1"), [])
        self.assertEqual(self.start(mounted=False), [])
        self.assertFalse(self.state_dir.exists())

    def test_rejects_invalid_pending_asset_and_record(self) -> None:
        self.previous("latest-old")
        for payload in (
            "1|latest-new|latest-old|../../other|100",
            "1|latest-new|latest-old|cu-v1-kokoro-deploy-cpu-amd64|100",
            f"1|latest-new|latest-old|{UPGRADE}|09",
            f"1|latest-new|latest-old|{UPGRADE}|100\nextra line",
            f"1|latest-new|latest-old|{UPGRADE}|100\n\n",
            f"1|latest-new|latest-old|{UPGRADE}|1\x000",
            "x" * 100_000,
        ):
            with self.subTest(payload=payload[:100]):
                self.pending.write_text(payload + "\n")
                self.assertEqual(self.start(), [])
                self.assertEqual(self.marker.read_text(), "latest-old\n")

    def test_failed_state_writes_leave_service_running_and_preserve_pending(self) -> None:
        self.previous("latest-old")
        self.assertEqual(self.start(fail_write="whisperlive.pending"), [])
        self.assertFalse(self.pending.exists())
        self.assertEqual(self.start(fail_write="whisperlive.version"), [UPGRADE])
        self.assertEqual(self.marker.read_text(), "latest-old\n")
        self.assertTrue(self.pending.exists())
        self.assertEqual(self.start(now=2_000_900), [UPGRADE])
        self.assertFalse(self.pending.exists())

    def test_unusable_state_does_not_interrupt_startup(self) -> None:
        self.state_dir.touch()
        self.assertEqual(self.start(), [])
        self.state_dir.unlink()
        self.state_dir.mkdir()
        self.marker.mkdir()
        self.assertEqual(self.start(), [])

    def test_symlink_or_fifo_never_used_as_state(self) -> None:
        self.previous("latest-old")
        target = self.root / "untouched"
        target.write_text("untouched")
        self.pending.symlink_to(target)
        self.assertEqual(self.start(), [])
        self.assertEqual(self.start(opt_out="1"), [])
        self.assertEqual(target.read_text(), "untouched")
        os.mkfifo(self.pending)
        self.assertEqual(self.start(), [])

    @unittest.skipUnless(MACOS or shutil.which("flock"), "flock is unavailable")
    def test_busy_stream_skips_without_waiting_and_releases_on_exit(self) -> None:
        self.state_dir.mkdir()
        lock = self.state_dir / "whisperlive.lock"
        lock.mkdir()
        descriptor = os.open(lock, os.O_RDONLY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.start(), [])
            self.assertFalse(self.pending.exists())
        finally:
            os.close(descriptor)
        # The mounted data now exists, so the next attempt is classified as an upgrade.
        self.assertEqual(self.start(), [UPGRADE])


if __name__ == "__main__":
    unittest.main()

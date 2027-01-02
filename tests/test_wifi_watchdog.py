"""wifi_watchdog.sh against fake ping/modprobe/systemctl/... on PATH.

Nothing here touches the real network, driver or power state.
"""
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FAKES = {
    # $T/net: "ok", "isp" (only the router answers) or "dead"
    "ping": '''net=$(cat "$T/net"); host=${@: -1}
[[ $net == ok || ( $net == isp && $host == 192.0.2.1 ) ]] && n=5 || n=0
echo "5 packets transmitted, $n received, 0% packet loss"; (( n ))''',
    "ip": 'echo "default via 192.0.2.1 dev wlp2s0"',
    "nmcli": 'cat "$T/radio"',
    "pgrep": "exit 1",
    "modprobe": 'echo "modprobe $*" >> "$T/calls"; [[ -e "$T/hang" ]] && exec sleep 3; exit 0',
    "systemctl": 'echo "systemctl $*" >> "$T/calls"',
    "curl": '[[ -e "$T/slackdown" ]] && exit 6; printf "%s\\n" "$@" >> "$T/slack"',
}


class WatchdogTest(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.t, ignore_errors=True)
        (self.t / "bin").mkdir()
        (self.t / "app/scripts").mkdir(parents=True)
        self.app = self.t / "app/scripts/wifi_watchdog.sh"
        shutil.copy(REPO / "scripts/wifi_watchdog.sh", self.app)
        (self.t / "app/.env").write_text('export SLACK_WEBHOOK_URL="http://fake.invalid"\n')
        for name, body in FAKES.items():
            p = self.t / "bin" / name
            p.write_text("#!/bin/bash\n" + body + "\n")
            p.chmod(0o755)
        (self.t / "radio").write_text("enabled\n")
        self.env = dict(os.environ, PATH=f"{self.t}/bin:{os.environ['PATH']}", T=str(self.t),
                        RUN_DIR=str(self.t / "run"), STATE_DIR=str(self.t / "state"),
                        UPTIME_FILE=str(self.t / "uptime"), RELOAD_PAUSE_SEC="0")
        self.net("ok")

    def net(self, state):
        (self.t / "net").write_text(state)

    def at(self, minute, **env):
        """One cron run at this many minutes of uptime."""
        (self.t / "uptime").write_text(f"{minute * 60}.00 1.00\n")
        # Output to a file: a hanging modprobe would keep a pipe open.
        with open(self.t / "out", "w+") as out:
            p = subprocess.run(["bash", self.app], stdout=out, stderr=out,
                               env={**self.env, **env})
            out.seek(0)
            text = out.read()
        self.assertEqual(p.returncode, 0, text)
        for line in text.splitlines():       # anything else is a shell error
            self.assertTrue(line.startswith("[wifi-watchdog] "), text)
        return text

    def every_2_min(self, start, end, **env):
        for m in range(start, end + 1, 2):
            self.at(m, **env)

    def read(self, name):
        f = self.t / name
        return f.read_text() if f.exists() else ""

    def reloads(self):
        return self.read("calls").count("modprobe -r mwifiex_pcie")

    def reboots(self):
        return self.read("calls").count("systemctl reboot")

    def test_online_is_silent(self):
        self.assertEqual(self.at(10), "")
        self.assertEqual(self.read("calls") + self.read("slack"), "")

    def test_short_outage_does_nothing(self):
        self.net("dead")
        self.every_2_min(10, 14)
        self.net("ok")
        self.assertIn("back after 6 min", self.at(16))
        self.assertEqual(self.read("calls") + self.read("slack"), "")

    def test_reload_then_slack_after_recovery(self):
        self.net("dead")
        self.every_2_min(10, 16)
        self.assertEqual(self.read("calls"),
                         "modprobe -r mwifiex_pcie\nmodprobe mwifiex_pcie\n")
        self.net("ok")
        (self.t / "slackdown").touch()
        self.assertIn("will retry", self.at(18))
        (self.t / "slackdown").unlink()
        self.at(20)
        self.at(22)
        self.assertEqual(self.read("slack").count("Wi-Fi recovered"), 1)
        self.assertIn("reloading mwifiex_pcie", self.read("slack"))

    def test_reboot_when_reload_does_not_help(self):
        self.net("dead")
        self.every_2_min(10, 38)
        self.assertEqual((self.reloads(), self.reboots()), (3, 0))
        self.at(40)
        self.assertEqual(self.reboots(), 1)

    def test_reboot_limit(self):
        self.net("dead")
        for _ in range(3):
            self.every_2_min(2, 32)
            shutil.rmtree(self.t / "run")    # what a reboot does to /run
        self.assertEqual(self.reboots(), 2)
        (self.t / "state/reboots").write_text(f"{int(time.time()) - 90000}\n" * 2)
        self.every_2_min(2, 32)              # the limit is per 24 h
        self.assertEqual(self.reboots(), 1 + 2)

    def test_isp_outage_reloads_once_and_never_reboots(self):
        self.net("isp")
        self.every_2_min(10, 60)
        self.assertEqual((self.reloads(), self.reboots()), (1, 0))

    def test_hanging_modprobe_does_not_block_the_reboot(self):
        (self.t / "hang").touch()
        self.net("dead")
        self.at(10)
        self.assertIn("still not finished", self.at(16, RELOAD_TIMEOUT_SEC="1"))
        self.at(40)
        self.assertEqual(self.reboots(), 1)

    def test_wifi_switched_off_on_purpose(self):
        (self.t / "radio").write_text("disabled\n")
        self.net("dead")
        self.every_2_min(10, 44)
        self.assertEqual(self.read("calls"), "")

    def test_dry_run(self):
        self.net("dead")
        self.every_2_min(10, 40, DRY_RUN="1")
        self.assertEqual(self.read("calls"), "")
        self.assertIn("rebooting", self.read("state/events"))


if __name__ == "__main__":
    unittest.main()

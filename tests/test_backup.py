"""End-to-end tests against a fake `aws` and `docker` on PATH (needs GNU tar).

    python3 -m unittest discover -s tests -v
"""
import datetime
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

FAKE_AWS = r'''#!/usr/bin/env python3
import json, os, shutil, sys
from pathlib import Path
box = Path(os.environ["FAKE_S3"]); a = sys.argv[1:]
loc = lambda u: box / u.split("/", 3)[3]
fail = box.parent / "fail"          # lines: "<substring> <times>|always"
line = " ".join(a)
if fail.exists():
    rules = [l.split() for l in fail.read_text().splitlines()]
    for r in rules:
        if r[0] in line and r[1] != "0":
            if r[1] != "always":
                r[1] = str(int(r[1]) - 1)
            fail.write_text("\n".join(" ".join(x) for x in rules))
            sys.exit(r[2] if len(r) > 2 else "Could not connect to the endpoint URL")
if a[:2] == ["s3", "cp"]:
    src, dst = a[2], a[3]
    if dst == "-":
        sys.stdout.buffer.write(loc(src).read_bytes())
    elif "--recursive" in a:
        shutil.copytree(loc(src), dst, dirs_exist_ok=True)
    else:
        out = loc(dst); out.parent.mkdir(parents=True, exist_ok=True)
        data = sys.stdin.buffer.read() if src == "-" else Path(src).read_bytes()
        out.write_bytes(data)
        with open(box.parent / "puts", "a") as f: f.write(out.name + "\n")
elif a[:2] == ["s3", "rm"]:
    shutil.rmtree(loc(a[2]))
elif a[:2] == ["s3api", "list-objects-v2"]:
    pre = a[a.index("--prefix") + 1]
    objs = [{"Key": str(p.relative_to(box)), "Size": p.stat().st_size,
             "LastModified": __import__("datetime").datetime.fromtimestamp(
                 p.stat().st_mtime, __import__("datetime").timezone.utc).isoformat()}
            for p in sorted(box.rglob("*")) if p.is_file()]
    objs = [o for o in objs if o["Key"].startswith(pre)]
    if objs: print(json.dumps({"Contents": objs}))
else:
    sys.exit("fake aws: " + line)
'''
FAKE_DOCKER = '''#!/bin/bash
echo "SELECT 1;"
[[ -e "$FAKE_S3/../dbfail" ]] && exit 1
echo "-- PostgreSQL database cluster dump complete"
'''


class BackupTest(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.t)
        for d in ("bin", "s3", "hdd/library/u", "hdd/upload", "hdd/thumbs", "compose"):
            (self.t / d).mkdir(parents=True)
        # A copy of scripts/, with Slack replaced by a file.
        shutil.copytree(REPO / "scripts", self.t / "app/scripts")
        self.script(self.t / "app/scripts/notify_slack.sh",
                    '#!/bin/bash\n[[ -e "$FAKE_S3/../slackdown" ]] && exit 6\nprintf "%s|" "$@" >> "$FAKE_S3/../slack"; echo >> "$FAKE_S3/../slack"\n')
        self.script(self.t / "bin/aws", FAKE_AWS)
        self.script(self.t / "bin/docker", FAKE_DOCKER)
        (self.t / "compose/docker-compose.yml").write_text("services: {}\n")
        (self.t / "compose/.env").write_text("X=1\n")
        (self.t / "hdd/thumbs/t.webp").write_text("thumb")
        for i in range(6):
            self.photo(f"library/u/写真 {i}.jpg", 400_000)
        self.env = dict(
            os.environ, PATH=f"{self.t}/bin:{os.environ['PATH']}", FAKE_S3=str(self.t / "s3"),
            S3_BUCKET="b", AWS_PROFILE="p", UPLOAD_LOCATION=str(self.t / "hdd"),
            BACKUP_TMPDIR=str(self.t / "hdd/.backup_tmp"),
            SNAPSHOT_DIR=str(self.t / "hdd/.backup_state"), COMPOSE_DIR=str(self.t / "compose"),
            PG_CONTAINER="pg", PG_USER="postgres", REQUIRE_MOUNT="0", PART_SIZE_MB="1",
            BACKOFF_BASE_SEC="0.01", NETWORK_PATIENCE_HOURS="0.00003")

    def script(self, path, text):
        path.write_text(text)
        path.chmod(0o755)

    def photo(self, name, size=1000, taken=None):
        p = self.t / "hdd" / name
        p.write_bytes(os.urandom(size))
        if taken:
            os.utime(p, (taken, taken))
        return p

    def run_backup(self, kind, ok=True, **env):
        p = subprocess.run([self.t / f"app/scripts/backup_{kind}.sh"], capture_output=True,
                           text=True, env={**self.env, **env})
        self.assertEqual(p.returncode == 0, ok, p.stdout + p.stderr)
        return p.stdout

    def restore(self):
        env = {**self.env, "RESTORE_DIR": str(self.t / "dl"), "TARGET_DIR": str(self.t / "out")}
        p = subprocess.run([self.t / "app/scripts/restore.sh", "extract"], capture_output=True,
                           text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout + p.stderr

    def assert_restored(self):
        src = {p.relative_to(self.t / "hdd"): p.read_bytes()
               for d in ("library", "upload") for p in (self.t / "hdd" / d).rglob("*") if p.is_file()}
        for rel, data in src.items():
            self.assertEqual((self.t / "out" / rel).read_bytes(), data, rel)

    def runs(self, kind):
        d = self.t / "s3" / kind
        return sorted(d.iterdir()) if d.exists() else []

    def slack(self):
        f = self.t / "slack"
        return f.read_text() if f.exists() else ""

    def fail(self, *rules):
        (self.t / "fail").write_text("\n".join(rules))

    def puts(self):
        f = self.t / "puts"
        return f.read_text().split() if f.exists() else []

    def test_full_incremental_restore(self):
        self.run_backup("full")
        m = json.loads((self.runs("full")[0] / "manifest.json").read_text())
        self.assertEqual((m["files"], m["parts"]), (6, 4))   # 3 media + 1 db/config
        # Uploaded today but taken years ago: `find -newer` used to miss this.
        self.photo("library/u/old.jpg", taken=1_500_000_000)
        self.run_backup("incremental")
        m = json.loads((self.runs("incremental")[0] / "manifest.json").read_text())
        self.assertEqual(m["files"], 1)
        self.restore()
        self.assert_restored()
        self.assertFalse((self.t / "out/thumbs").exists())
        self.assertTrue((self.t / "out/.env").exists())
        self.assertEqual(list((self.t / "hdd/.backup_tmp").glob("part_*")), [])

    def test_short_outage_is_retried(self):
        self.fail("part_00001 2")
        self.run_backup("full", NETWORK_PATIENCE_HOURS="1")
        self.assertIn("SUCCESS", self.slack())

    def test_long_outage_fails_then_resumes_without_reupload(self):
        self.fail("part_00002 always")
        self.run_backup("full", ok=False)
        self.assertIn("FAILED", self.slack())
        self.assertNotIn("SUCCESS", self.slack())
        self.assertFalse((self.runs("full")[0] / "manifest.json").exists())
        self.run_backup("resume", ok=False)
        self.assertEqual(self.slack().count("FAILED"), 1)    # no hourly spam
        self.fail()
        self.photo("library/u/late.jpg")
        self.run_backup("resume")
        self.assertEqual(len(self.runs("full")), 1)
        self.assertEqual(self.puts().count("part_00000"), 1)
        self.assertIn("SUCCESS", self.slack())
        self.run_backup("incremental")
        self.restore()
        self.assert_restored()

    def test_failure_notice_is_retried_until_slack_accepts_it(self):
        self.fail("part_00002 always")
        (self.t / "slackdown").touch()       # the outage hits Slack as well
        self.run_backup("full", ok=False)
        self.assertEqual(self.slack(), "")
        (self.t / "slackdown").unlink()
        self.run_backup("resume", ok=False)
        self.run_backup("resume", ok=False)
        self.assertEqual(self.slack().count("FAILED"), 1)

    def test_failed_incremental_is_not_lost(self):
        self.run_backup("full")
        self.photo("library/u/a.jpg")
        self.fail("incremental/ always")
        self.run_backup("incremental", ok=False)
        self.fail()
        self.photo("library/u/b.jpg")
        self.run_backup("incremental")
        self.restore()
        self.assert_restored()

    def test_missing_part_is_detected_and_reuploaded(self):
        self.fail("manifest.json always")
        self.run_backup("full", ok=False)
        (self.runs("full")[0] / "part_00001").unlink()
        self.fail()
        self.run_backup("resume")
        self.assertEqual(self.puts().count("part_00001"), 2)
        self.restore()
        self.assert_restored()

    def test_file_deleted_before_its_part_is_built(self):
        self.fail("part_00000 always")
        self.run_backup("full", ok=False)
        (self.t / "hdd/library/u/写真 5.jpg").unlink()
        self.fail()
        self.run_backup("resume")
        self.assertEqual(json.loads((self.runs("full")[0] / "manifest.json").read_text())["files"], 5)

    def test_access_denied_fails_fast(self):
        self.fail("part_00000 always AccessDenied")
        self.run_backup("full", ok=False, NETWORK_PATIENCE_HOURS="12", BACKOFF_BASE_SEC="1")
        self.assertIn("AccessDenied", self.slack())

    def test_db_dump_failure(self):
        (self.t / "dbfail").touch()
        self.run_backup("full", ok=False)
        self.assertEqual(self.runs("full"), [])

    def test_unmounted_disk(self):
        self.run_backup("incremental", ok=False, REQUIRE_MOUNT="1")
        self.assertIn("not mounted", self.slack())
        self.assertFalse((self.t / "hdd/.backup_tmp").exists())

    def test_unreadable_env_is_a_warning(self):
        (self.t / "compose/.env").unlink()
        self.run_backup("full")
        self.assertIn("SUCCESS", self.slack())
        self.assertIn("WARNING", self.slack())

    def test_recent_full_becomes_incremental(self):
        self.run_backup("full")
        self.run_backup("full")
        self.assertEqual((len(self.runs("full")), len(self.runs("incremental"))), (1, 1))

    def test_resume_is_noop(self):
        self.run_backup("resume")
        self.assertEqual((self.puts(), self.slack()), ([], ""))

    def legacy(self, kind, date, parts, manifest_parts=None, age_days=230):
        d = self.t / "s3" / kind / date
        d.mkdir(parents=True)
        for i in parts:
            (d / f"part_{i:03d}").write_bytes(b"x" * 10)
        if manifest_parts is not None:
            (d / "manifest.json").write_text(json.dumps(
                {"type": kind, "date": date, "parts": manifest_parts,
                 "total_size_bytes": manifest_parts * 10}))
        when = datetime.datetime.now().timestamp() - age_days * 86400
        for p in d.iterdir():
            os.utime(p, (when, when))
        return d

    def test_old_full_deletion(self):
        may = self.legacy("full", "20260509T125322Z", range(4), 4)
        july = self.legacy("full", "20260630T180001Z", [0, 1, 2, 4], age_days=200)
        self.fail("part_00002 always")
        self.run_backup("full", ok=False, AUTO_DELETE_OLD_FULLS="1")
        self.assertTrue(may.exists())          # a failed full deletes nothing
        self.fail()
        self.run_backup("resume")
        self.assertTrue(may.exists())          # off by default
        self.run_backup("full", FORCE_FULL="1", AUTO_DELETE_OLD_FULLS="1")
        self.assertFalse(may.exists())
        self.assertTrue(july.exists())         # incomplete: a human decides

    def test_chain_skips_incomplete(self):
        self.legacy("full", "20260509T125322Z", range(4), 4)
        self.legacy("full", "20260630T180001Z", [0, 1, 2, 4])
        self.legacy("incremental", "20260704T180001Z", [], 1)
        self.legacy("incremental", "20260711T180001Z", [0], 1)
        p = subprocess.run([self.t / "app/scripts/restore.sh", "latest"], capture_output=True,
                           text=True, env=self.env)
        self.assertIn("full/20260509T125322Z\n  incremental/20260711T180001Z\n", p.stdout)
        self.assertIn("skipping full/20260630T180001Z", p.stderr)
        self.assertIn("skipping incremental/20260704T180001Z", p.stderr)


class LambdaTest(unittest.TestCase):
    def test_incomplete_backups_do_not_count(self):
        sys.modules["boto3"] = types.SimpleNamespace(client=lambda _: None)
        os.environ.update(SLACK_WEBHOOK_URL="x", BUCKET="b")
        spec = importlib.util.spec_from_file_location("lam", REPO / "aws-setup/05_lambda_function.py")
        lam = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lam)
        now = datetime.datetime.now(datetime.timezone.utc)

        def objs(kind, date, names, days):
            return [{"Key": f"{kind}/{date}/{n}", "Size": 1,
                     "LastModified": now - datetime.timedelta(days=days)} for n in names]
        full = objs("full", "A", ["part_000", "manifest.json"], 233)
        broken = objs("full", "B", ["part_000", "part_002", "manifest.json"], 10)
        inc = objs("incremental", "C", ["part_00000", "manifest.json"], 1)
        posts = []
        lam.post_slack = posts.append
        lam.list_all = lambda p: full + broken if p == "full/" else inc
        self.assertEqual(lam.lambda_handler({}, None)["status"], "alert")
        self.assertIn("INCOMPLETE", posts[0])
        lam.list_all = lambda p: objs("full", "D", ["part_00000", "manifest.json"], 2) if p == "full/" else inc
        self.assertEqual(lam.lambda_handler({}, None)["status"], "ok")


if __name__ == "__main__":
    unittest.main()

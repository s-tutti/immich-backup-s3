#!/usr/bin/env python3
"""Resumable Immich -> S3 Glacier Deep Archive backup (stdlib only).

Commands:
    full          start (or resume) a full backup
    incremental   upload every file that is not in the ledger yet
    resume        finish an interrupted run; silent no-op when there is none
    chain         print the newest *complete* full + later complete incrementals

How it works:
  - Files are grouped into ~5 GiB parts. Every part is an independent tar, so
    a failed upload only costs that one part, and `cat part_* | tar -ix` still
    restores everything.
  - Progress is committed to SQLite after each part. A reboot, network outage
    or crash loses at most the part in flight.
  - "Already backed up" is decided by the ledger (path + size + mtime), never
    by comparing mtime with the last run: Immich sets mtime to the date the
    photo was taken, so `find -newer` misses photos uploaded later.
  - manifest.json is written last, only after S3 lists every part with the
    expected size. No manifest = not a usable backup.

Configuration comes from the environment (the .sh wrappers source .env).
"""
import concurrent.futures
import datetime
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
EXCLUDED_TOP = {b"thumbs", b"encoded-video", b"backups", b".backup_tmp",
                b".backup_state", b"lost+found"}
DUMP_END = b"PostgreSQL database cluster dump complete"
# Retrying cannot fix these, so report them right away.
PERMANENT_ERRORS = ("AccessDenied", "NoSuchBucket", "InvalidAccessKeyId",
                    "SignatureDoesNotMatch", "could not be found")


class BackupError(Exception):
    pass


class PermanentError(BackupError):
    pass


def log(msg):
    now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    print(f"{now} {msg}", flush=True)


def need(name):
    value = os.environ.get(name)
    if not value:
        raise BackupError(f"{name} is not set")
    return value


def number(name, default):
    return float(os.environ.get(name) or default)


# ---------------------------------------------------------------- S3 --------

class S3:
    def __init__(self):
        self.bucket = need("S3_BUCKET")
        self.profile = need("AWS_PROFILE")
        self.backoff = number("BACKOFF_BASE_SEC", 30)
        self.patience = number("NETWORK_PATIENCE_HOURS", 12) * 3600

    def _run(self, args, timeout, stdin=None):
        env = dict(os.environ, AWS_RETRY_MODE="standard", AWS_MAX_ATTEMPTS="10",
                   AWS_PAGER="")
        try:
            p = subprocess.run(["aws", *args, "--profile", self.profile],
                               input=stdin, capture_output=True, env=env,
                               timeout=timeout)
        except subprocess.TimeoutExpired:
            raise BackupError(f"aws {args[0]} {args[1]}: no result in {timeout:.0f}s")
        if p.returncode != 0:
            err = p.stderr.decode(errors="replace").strip()[-600:]
            kind = PermanentError if any(e in err for e in PERMANENT_ERRORS) else BackupError
            raise kind(f"aws {args[0]} {args[1]} exit={p.returncode}: {err}")
        return p.stdout

    def retry(self, what, fn):
        """Ride out network outages: keep trying until `patience` runs out."""
        deadline = time.monotonic() + self.patience
        delay = self.backoff
        while True:
            try:
                return fn()
            except PermanentError:
                raise
            except BackupError as e:
                if time.monotonic() + delay > deadline:
                    raise
                log(f"{what}: {e} -- retrying in {delay:.0f}s")
                time.sleep(delay)
                delay = min(delay * 2, 900)

    def list(self, prefix):
        out = self.retry(f"list {prefix}", lambda: self._run(
            ["s3api", "list-objects-v2", "--bucket", self.bucket,
             "--prefix", prefix, "--output", "json"], 300))
        contents = (json.loads(out) if out.strip() else {}).get("Contents") or []
        return {o["Key"]: o for o in contents}

    def upload(self, path, key, sha256):
        size = path.stat().st_size
        self.retry(f"upload {key}", lambda: self._run(
            ["s3", "cp", str(path), f"s3://{self.bucket}/{key}",
             "--storage-class", "DEEP_ARCHIVE", "--checksum-algorithm", "SHA256",
             "--no-progress", "--metadata", f"sha256={sha256}"],
            max(1800, size / 500_000)))

    def put_text(self, key, text):
        self.retry(f"upload {key}", lambda: self._run(
            ["s3", "cp", "-", f"s3://{self.bucket}/{key}",
             "--storage-class", "STANDARD"], 300, stdin=text.encode()))

    def get_text(self, key):
        return self.retry(f"read {key}", lambda: self._run(
            ["s3", "cp", f"s3://{self.bucket}/{key}", "-"], 300)).decode()

    def delete_prefix(self, prefix):
        self._run(["s3", "rm", f"s3://{self.bucket}/{prefix}", "--recursive"], 3600)


def backups_on_s3(s3, kind):
    """{date: {"objects": {name: size}, "modified": iso}} for full|incremental."""
    groups = {}
    for key, obj in s3.list(f"{kind}/").items():
        bits = key.split("/")
        if len(bits) != 3 or not bits[2]:
            continue
        g = groups.setdefault(bits[1], {"objects": {}, "modified": ""})
        g["objects"][bits[2]] = obj["Size"]
        g["modified"] = max(g["modified"], obj["LastModified"])
    return groups


def incomplete_reason(s3, kind, date, objects):
    """None when every part listed in the manifest exists, else the reason."""
    if "manifest.json" not in objects:
        return "manifest.json is missing"
    m = json.loads(s3.get_text(f"{kind}/{date}/manifest.json"))
    sizes = [v for k, v in objects.items() if k.startswith("part_")]
    if len(sizes) != m["parts"]:
        return f"{len(sizes)} of {m['parts']} parts present"
    if sum(sizes) != m["total_size_bytes"]:
        return f"size {sum(sizes)} != manifest {m['total_size_bytes']}"
    return None


# ------------------------------------------------------------- state --------

SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger(path BLOB PRIMARY KEY, size INT, mtime_ns INT);
CREATE TABLE IF NOT EXISTS run(id TEXT PRIMARY KEY, type TEXT, status TEXT, finished REAL);
CREATE TABLE IF NOT EXISTS part(run TEXT, idx INT, done INT, size INT, sha256 TEXT,
                                PRIMARY KEY(run, idx));
CREATE TABLE IF NOT EXISTS part_file(run TEXT, idx INT, path BLOB, size INT, mtime_ns INT);
CREATE INDEX IF NOT EXISTS part_file_i ON part_file(run, idx);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
"""


class Backup:
    def __init__(self):
        self.root = Path(need("UPLOAD_LOCATION"))
        self.tmp = Path(need("BACKUP_TMPDIR"))
        self.state = Path(need("SNAPSHOT_DIR"))
        self.compose = Path(need("COMPOSE_DIR"))
        self.part_bytes = int(number("PART_SIZE_MB", 5120) * 1024 * 1024)
        # Checked before any mkdir: with the HDD unplugged, the paths would
        # otherwise be created on (or fail against) the empty mount point.
        if os.environ.get("REQUIRE_MOUNT", "1") == "1" and not os.path.ismount(self.root):
            raise BackupError(f"{self.root} is not mounted (is the HDD connected?)")
        self.tmp.mkdir(exist_ok=True)
        self.state.mkdir(exist_ok=True)
        self.lock = open(self.state / "lock", "w")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another backup is running; nothing to do")
            sys.exit(0)
        for old in [*self.tmp.glob("part_*"), *self.tmp.glob("tar_pipe.*")]:
            old.unlink()
        self.db = sqlite3.connect(self.state / "ledger.sqlite")
        self.db.executescript(SCHEMA)
        self.s3 = S3()
        self.warnings = []

    # -- planning --

    def scan(self):
        """Yield (relative path, stat, is_dir); an unreadable dir is an error."""
        def fail(e):
            raise BackupError(f"cannot read {e.filename}: {e.strerror}")
        root = os.fsencode(self.root)
        for cur, dirs, files in os.walk(root, onerror=fail):
            if cur == root:
                dirs[:] = [d for d in dirs if d not in EXCLUDED_TOP]
            dirs.sort()
            for name in sorted(files):
                full = os.path.join(cur, name)
                try:
                    st = os.lstat(full)
                except FileNotFoundError:
                    continue
                yield os.path.relpath(full, root), st

    def plan(self, kind):
        while True:   # IDs have one-second resolution; never reuse one
            run = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            if not self.db.execute("SELECT 1 FROM run WHERE id=?", (run,)).fetchone():
                break
            time.sleep(0.2)
        # Before the scan, so every photo the dump references is in this backup.
        self.dump_db(run)
        known = {} if kind == "full" else {
            bytes(p): (s, m) for p, s, m in
            self.db.execute("SELECT path, size, mtime_ns FROM ledger")}
        rows, idx, filled = [], 0, 0
        for path, st in self.scan():
            if known.get(path) == (st.st_size, st.st_mtime_ns):
                continue
            if filled and filled + st.st_size > self.part_bytes:
                idx, filled = idx + 1, 0
            rows.append((run, idx, path, st.st_size, st.st_mtime_ns))
            filled += st.st_size + 1024
        if kind == "full" and not rows:
            raise BackupError(f"no files found under {self.root}")
        # The last part holds the DB dump and config (it has no part_file rows).
        count = (idx + 1 if rows else 0) + 1
        with self.db:
            self.db.execute("INSERT INTO run VALUES(?,?,'pending',NULL)", (run, kind))
            self.db.executemany("INSERT INTO part_file VALUES(?,?,?,?,?)", rows)
            self.db.executemany("INSERT INTO part VALUES(?,?,0,NULL,NULL)",
                                [(run, i) for i in range(count)])
        log(f"{kind} {run}: {len(rows)} files, {sum(r[3] for r in rows) / 1e9:.1f} GB, "
            f"{count} parts")
        return run

    def pending(self):
        return self.db.execute(
            "SELECT id, type FROM run WHERE status='pending' ORDER BY id LIMIT 1").fetchone()

    def last_full(self):
        return self.db.execute(
            "SELECT max(finished) FROM run WHERE type='full' AND status='complete'").fetchone()[0]

    # -- building parts --

    def dump_db(self, run):
        """pg_dumpall into tmp; a resumed run reuses the dump it started with."""
        final = self.tmp / f"db_{run}.sql"
        if final.exists():
            return final
        part = self.tmp / f"part_db_{run}"
        with open(part, "wb") as out:
            # No `docker exec -t`: a TTY turns LF into CRLF and mixes in stderr.
            p = subprocess.run(["docker", "exec", need("PG_CONTAINER"), "pg_dumpall",
                                "-U", need("PG_USER")], stdout=out, stderr=subprocess.PIPE)
        with open(part, "rb") as f:
            f.seek(max(0, part.stat().st_size - 4096))
            complete = DUMP_END in f.read()
        if p.returncode != 0 or not complete:
            raise BackupError(f"pg_dumpall exit={p.returncode} complete={complete}: "
                              f"{p.stderr.decode(errors='replace')[-300:]}")
        part.rename(final)
        return final

    def tar(self, out, args=(), names=None):
        """Run tar -> file, hashing on the way. Returns (exit code, sha256, stderr)."""
        sha = hashlib.sha256()
        err_path, list_path = f"{out}.err", f"{out}.list"
        if names is not None:
            Path(list_path).write_bytes(b"".join(b"./" + n + b"\0" for n in names))
            args = ["-C", str(self.root), "--no-recursion", "--null",
                    f"--files-from={list_path}"]
        try:
            with open(out, "wb") as f, open(err_path, "wb") as err:
                p = subprocess.Popen(["tar", "-cf", "-", *args],
                                     stdout=subprocess.PIPE, stderr=err)
                while chunk := p.stdout.read(1 << 20):
                    sha.update(chunk)
                    f.write(chunk)
                code = p.wait()
            return code, sha.hexdigest(), Path(err_path).read_text(errors="replace")[-400:]
        finally:
            for x in (err_path, list_path):
                Path(x).unlink(missing_ok=True)

    def build(self, run, idx, planned, dirs):
        """Create one part locally. Returns (path, sha256, [files actually in it])."""
        out = self.tmp / f"part_{idx:05d}"
        expected = sum(size for _, size in planned)
        free = shutil.disk_usage(self.tmp).free
        if free < expected + (1 << 30):
            raise BackupError(f"not enough space in {self.tmp}: {free / 1e9:.0f} GB free")
        if not planned:
            args = ["-C", str(self.tmp), f"db_{run}.sql", "-C", str(self.compose)]
            for name in ("docker-compose.yml", ".env"):
                if os.access(self.compose / name, os.R_OK):
                    args.append(name)
                else:
                    self.warnings.append(f"{self.compose / name} is not readable; not backed up")
            code, sha, err = self.tar(out, args)
            if code != 0:
                raise BackupError(f"tar exit={code}: {err}")
            return out, sha, []
        for _ in range(3):
            files = []
            for path, _size in planned:
                try:
                    st = os.lstat(os.path.join(os.fsencode(self.root), path))
                except FileNotFoundError:
                    continue   # deleted in Immich since planning
                files.append((path, st.st_size, st.st_mtime_ns))
            code, sha, err = self.tar(out, names=dirs + [f[0] for f in files])
            # 1 = a file changed while being read. Its new mtime will not match
            # what we record here, so the next incremental picks it up again.
            if code in (0, 1):
                return out, sha, files
            # 2 = usually a file deleted mid-read: re-stat and try again.
        raise BackupError(f"tar exit={code}: {err}")

    # -- running --

    def execute(self, run, kind):
        self.dump_db(run)
        prefix = f"{kind}/{run}/"
        for attempt in range(3):
            self.upload_pending(run, prefix)
            missing = self.verify(run, prefix)
            if not missing:
                break
            log(f"{prefix}: parts {missing} missing or wrong size on S3; uploading again")
            with self.db:
                self.db.executemany("UPDATE part SET done=0 WHERE run=? AND idx=?",
                                    [(run, i) for i in missing])
        else:
            raise BackupError(f"parts {missing} still wrong on S3 after 3 attempts")
        self.finish(run, kind, prefix)

    def upload_pending(self, run, prefix):
        todo = [i for i, in self.db.execute(
            "SELECT idx FROM part WHERE run=? AND done=0 ORDER BY idx", (run,))]
        total = self.db.execute("SELECT count(*) FROM part WHERE run=?", (run,)).fetchone()[0]

        def job(idx):
            planned = [(bytes(p), s) for p, s in self.db.execute(
                "SELECT path, size FROM part_file WHERE run=? AND idx=?", (run, idx))]
            dirs = sorted({d for p, _ in planned for d in parents(p)})
            return pool.submit(self.build, run, idx, planned, dirs)

        # Build one part ahead while the current one uploads: at most two parts
        # exist on disk. SQLite stays on this thread.
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            ahead = job(todo[0]) if todo else None
            for n, idx in enumerate(todo):
                path, sha, files = ahead.result()
                ahead = job(todo[n + 1]) if n + 1 < len(todo) else None
                self.s3.upload(path, f"{prefix}part_{idx:05d}", sha)
                size = path.stat().st_size
                with self.db:
                    self.db.execute("DELETE FROM part_file WHERE run=? AND idx=?", (run, idx))
                    self.db.executemany("INSERT INTO part_file VALUES(?,?,?,?,?)",
                                        [(run, idx, *f) for f in files])
                    self.db.execute("UPDATE part SET done=1, size=?, sha256=? "
                                    "WHERE run=? AND idx=?", (size, sha, run, idx))
                path.unlink()
                log(f"{prefix}part_{idx:05d} uploaded ({total - len(todo) + n + 1}/{total}, "
                    f"{size / 1e9:.1f} GB)")

    def verify(self, run, prefix):
        remote = self.s3.list(prefix)
        return [idx for idx, size in self.db.execute(
                    "SELECT idx, size FROM part WHERE run=? ORDER BY idx", (run,))
                if remote.get(f"{prefix}part_{idx:05d}", {}).get("Size") != size]

    def finish(self, run, kind, prefix):
        parts = self.db.execute("SELECT idx, size, sha256 FROM part WHERE run=? ORDER BY idx",
                                (run,)).fetchall()
        files = self.db.execute("SELECT count(*) FROM part_file WHERE run=?", (run,)).fetchone()[0]
        total = sum(p[1] for p in parts)
        self.s3.put_text(prefix + "manifest.json", json.dumps({
            "version": 2, "type": kind, "date": run, "parts": len(parts),
            "total_size_bytes": total, "files": files, "warnings": self.warnings,
            "part_list": [{"name": f"part_{i:05d}", "size": s, "sha256": h}
                          for i, s, h in parts]}))
        with self.db:
            if kind == "full":
                self.db.execute("DELETE FROM ledger")
            self.db.execute("INSERT OR REPLACE INTO ledger "
                            "SELECT path, size, mtime_ns FROM part_file WHERE run=?", (run,))
            self.db.execute("UPDATE run SET status='complete', finished=? WHERE id=?",
                            (time.time(), run))
            self.db.execute("DELETE FROM part_file WHERE run=?", (run,))
            self.db.execute("DELETE FROM meta WHERE k='last_failure'")
        for old in sorted(self.tmp.glob("db_*.sql"))[:-3]:
            old.unlink()
        log(f"{kind} {run}: complete ({files} files, {total / 1e9:.1f} GB)")
        if kind == "full":
            try:
                self.cleanup_old_fulls(run)
            except BackupError as e:
                self.warnings.append(f"old-full cleanup failed: {e}")
        detail = f"{files} files, {total / 1e9:.1f} GB, verified on S3"
        if self.warnings:
            detail += "\nWARNING: " + "; ".join(self.warnings)
        notify(kind, run, len(parts), "SUCCESS", detail)
        self.warnings = []

    def cleanup_old_fulls(self, new):
        """Delete expired complete fulls. Off unless AUTO_DELETE_OLD_FULLS=1."""
        groups = backups_on_s3(self.s3, "full")
        reason = incomplete_reason(self.s3, "full", new, groups.get(new, {"objects": {}})["objects"])
        if reason:
            raise BackupError(f"new full {new} is not complete ({reason}); nothing deleted")
        keep_days = number("RETENTION_DAYS", 190)
        now = datetime.datetime.now(datetime.timezone.utc)
        for date, g in sorted(groups.items()):
            age = (now - datetime.datetime.fromisoformat(g["modified"])).days
            if date >= new or age < keep_days:
                continue
            if "manifest.json" not in g["objects"]:
                log(f"full/{date}: incomplete, {age}d old; delete by hand when not needed")
            elif os.environ.get("AUTO_DELETE_OLD_FULLS") == "1":
                log(f"deleting full/{date} ({age}d old)")
                self.s3.delete_prefix(f"full/{date}/")
            else:
                log(f"full/{date}: {age}d old, kept (AUTO_DELETE_OLD_FULLS is not 1)")

    def main(self, command):
        os.nice(10)
        resumed = self.pending()
        if resumed:
            log(f"resuming {resumed[1]} {resumed[0]}")
            self.execute(*resumed)
        if command == "resume" or (resumed and resumed[1] == command == "full"):
            return
        last = self.last_full()
        if command == "incremental" and last is None:
            log("no completed full in the ledger; running a full instead")
            command = "full"
        elif command == "full" and last and os.environ.get("FORCE_FULL") != "1":
            days = (time.time() - last) / 86400
            if days < number("MIN_FULL_INTERVAL_DAYS", 30):
                log(f"last full finished {days:.0f}d ago; running an incremental instead")
                command = "incremental"
        self.execute(self.plan(command), command)

    def report_failure(self, command, message):
        """Post to Slack, but not the same failure every hour (hourly resume).

        Recorded only once Slack has accepted it: a network outage breaks the
        upload and the notification alike, and the next run must try again.
        """
        digest = re.sub(r"\d+", "", message)[:200]
        row = self.db.execute("SELECT v FROM meta WHERE k='last_failure'").fetchone()
        if row:
            when, old = json.loads(row[0])
            if old == digest and time.time() - when < 20 * 3600:
                return
        if notify(command, "-", 0, "FAILED", message[:600] +
                  "\nProgress is saved; the hourly resume continues from here."):
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO meta VALUES('last_failure',?)",
                                (json.dumps([time.time(), digest]),))


def parents(path):
    while path := os.path.dirname(path):
        yield path


def notify(kind, date, parts, status, detail):
    """Return whether Slack accepted the message."""
    for attempt in range(5):
        if attempt:
            time.sleep(number("BACKOFF_BASE_SEC", 30))
        p = subprocess.run([str(SCRIPT_DIR / "notify_slack.sh"), kind, date, str(parts),
                            status, detail], capture_output=True)
        if p.returncode == 0:
            return True
    # The daily Lambda check still catches a missing backup.
    log(f"Slack notification failed: {p.stderr.decode(errors='replace')[-200:]}")
    return False


def print_chain():
    s3 = S3()
    full = None
    for date, g in sorted(backups_on_s3(s3, "full").items(), reverse=True):
        reason = incomplete_reason(s3, "full", date, g["objects"])
        if reason is None:
            full = date
            break
        print(f"WARNING: skipping full/{date}: {reason}", file=sys.stderr)
    if full is None:
        raise BackupError("no complete full backup on S3")
    print(full)
    for date, g in sorted(backups_on_s3(s3, "incremental").items()):
        if date > full:
            reason = incomplete_reason(s3, "incremental", date, g["objects"])
            if reason is None:
                print(date)
            else:
                print(f"WARNING: skipping incremental/{date}: {reason}; "
                      "files from that week may be missing", file=sys.stderr)


def main():
    command = sys.argv[1] if len(sys.argv) == 2 else ""
    if command == "chain":
        try:
            print_chain()
        except BackupError as e:
            sys.exit(f"ERROR: {e}")
        return
    if command not in ("full", "incremental", "resume"):
        sys.exit(__doc__)
    backup = None
    try:
        backup = Backup()
        backup.main(command)
    except Exception as e:   # anything unexpected must reach Slack too
        message = f"{type(e).__name__}: {e}"
        log(f"FAILED {message}")
        # Without the HDD there is no state to resume; the scheduled full and
        # incremental runs report that, the hourly resume stays quiet.
        if backup:
            backup.report_failure(command, message)
        elif command != "resume":
            notify(command, "-", 0, "FAILED", message[:600])
        sys.exit(1)


if __name__ == "__main__":
    main()

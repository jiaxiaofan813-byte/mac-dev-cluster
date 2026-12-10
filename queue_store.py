"""Coordinator state lives on one Mac. Workers communicate over standard input/output."""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
import uuid

from bundles import fingerprint, LIMIT, snapshot, unpack

LEASE = 180
PUBLIC = "id,action,profile,state,node,created,finished,digest,error"
WIRE_LIMIT = LIMIT + 16 * 1024 * 1024


class Queue:
    def __init__(self, root):
        self.root = root.resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name in ("inputs", "results"):
            (self.root / name).mkdir(mode=0o700, exist_ok=True)
        with self.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, action TEXT, profile TEXT, spec TEXT, digest TEXT,
                state TEXT, node TEXT, token TEXT, expires REAL, created REAL,
                finished REAL, error TEXT)""")

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(str(self.root / "queue.sqlite"), timeout=15)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    def submit(self, root, spec):
        if self.root == root or root in self.root.parents:
            raise ValueError("Keep cluster state outside the project")
        with tempfile.TemporaryDirectory(dir=self.root) as stage:
            bundle = Path(stage) / "input.zip"
            digest = snapshot(root, bundle)
            os.replace(bundle, self.root / "inputs" / (digest + ".zip"))
        job = uuid.uuid4().hex
        with self.db() as db:
            db.execute("""INSERT INTO jobs(id,action,profile,spec,digest,state,created)
                          VALUES (?,?,?,?,?,'queued',?)""",
                       (job, spec["action"], spec["profile"], json.dumps(spec), digest, time.time()))
        return {"id": job, "snapshot": digest}

    def sweep(self, db):
        db.execute("""UPDATE jobs SET state='interrupted',finished=?,error='Worker lease expired'
                      WHERE state='running' AND expires<=?""", (time.time(), time.time()))

    def status(self, job=None):
        with self.db() as db:
            self.sweep(db)
            if job:
                row = db.execute("SELECT " + PUBLIC + " FROM jobs WHERE id=?", (job,)).fetchone()
                if row is None:
                    raise ValueError("Unknown job")
                return dict(row)
            return [dict(r) for r in db.execute("SELECT " + PUBLIC + " FROM jobs ORDER BY created DESC LIMIT 100")]

    def claim(self, node, profile):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            self.sweep(db)
            if db.execute("SELECT 1 FROM jobs WHERE state='running' AND node=?", (node,)).fetchone():
                return None
            row = db.execute("""SELECT * FROM jobs WHERE state='queued' AND profile=?
                                ORDER BY created,id LIMIT 1""", (profile,)).fetchone()
            if row is None:
                return None
            token = uuid.uuid4().hex
            db.execute("UPDATE jobs SET state='running',node=?,token=?,expires=? WHERE id=?",
                       (node, token, time.time() + LEASE, row["id"]))
            return dict(id=row["id"], token=token, digest=row["digest"], spec=json.loads(row["spec"]))

    def owned(self, db, req):
        row = db.execute("""SELECT * FROM jobs WHERE id=? AND token=? AND state='running'
                            AND expires>?""", (req["id"], req["token"], time.time())).fetchone()
        if row is None:
            raise ValueError("Lease no longer active")
        return row

    def pulse(self, req):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            self.owned(db, req)
            db.execute("UPDATE jobs SET expires=? WHERE id=?", (time.time() + LEASE, req["id"]))

    def input(self, req, out):
        with self.db() as db:
            digest = self.owned(db, req)["digest"]
        with (self.root / "inputs" / (digest + ".zip")).open("rb") as src:
            shutil.copyfileobj(src, out)

    def finish(self, req, stream):
        # The worker may have lost the reply to an already committed upload.
        with self.db() as db:
            prior = db.execute("SELECT state FROM jobs WHERE id=? AND token=?",
                               (req["id"], req["token"])).fetchone()
            if prior and prior["state"] in ("succeeded", "failed"):
                return {"state": prior["state"]}
        self.pulse(req)
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            archive = Path(tmp) / "output.zip"
            size = int(req["size"])
            if not 0 < size <= WIRE_LIMIT:
                raise ValueError("Invalid result size")
            with archive.open("xb") as out:
                remaining = size
                while remaining:
                    block = stream.read(min(remaining, 1024 * 1024))
                    if not block:
                        raise ValueError("Incomplete result transfer")
                    out.write(block)
                    remaining -= len(block)
            if fingerprint(archive) != req["sha256"]:
                raise ValueError("Result checksum mismatch")
            ready = Path(tmp) / "ready"
            unpack(archive, ready)
            with self.db() as db:
                db.execute("BEGIN IMMEDIATE")
                self.owned(db, req)
                dst = self.root / "results" / req["id"]
                # A previous crash after rename but before commit can leave a complete bundle.
                if not dst.exists():
                    ready.rename(dst)
                state = "succeeded" if req["ok"] else "failed"
                db.execute("UPDATE jobs SET state=?,finished=?,error=? WHERE id=?",
                           (state, time.time(), req.get("error"), req["id"]))
        return {"state": state}

    def cancel(self, job):
        with self.db() as db:
            changed = db.execute("""UPDATE jobs SET state='cancelled',finished=?
                                  WHERE id=? AND state='queued'""", (time.time(), job)).rowcount
            if not changed:
                raise ValueError("Only queued jobs can be cancelled in this version")
        return self.status(job)

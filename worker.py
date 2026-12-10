import fcntl
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from apple import ready, run_job
from bundles import fingerprint, pack_results, unpack
from queue_store import LEASE


class Client:
    def __init__(self, args):
        if args.coordinator:
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._@-]*", args.coordinator):
                raise ValueError("Use a configured SSH hostname or alias")
            self.command = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                            "-o", "StrictHostKeyChecking=yes", "-o", "ServerAliveInterval=10",
                            "-o", "ServerAliveCountMax=2", args.coordinator,
                            "python3 mac-dev-cluster/cluster.py relay"]
        else:
            self.command = [sys.executable, str(Path(__file__).with_name("cluster.py")),
                            "--state", str(args.state), "relay"]

    def call(self, op, fields, payload=None, destination=None):
        # A file-backed request keeps large artifacts out of memory.
        with tempfile.TemporaryFile() as request:
            request.write((json.dumps(dict(fields, op=op)) + "\n").encode())
            if payload is not None:
                with payload.open("rb") as src:
                    shutil.copyfileobj(src, request)
            request.seek(0)
            response = subprocess.run(self.command, stdin=request,
                                      stdout=destination if destination else subprocess.PIPE,
                                      stderr=subprocess.PIPE, timeout=120)
            if response.returncode:
                raise RuntimeError(response.stderr.decode(errors="replace")[-1000:].strip())
            if destination is None:
                return json.loads(response.stdout)


def execute(args, client, job):
    auth = {k: job[k] for k in ("id", "token")}
    done, lost = threading.Event(), threading.Event()

    def pulse():
        last = time.monotonic()
        while not done.wait(10):
            try:
                client.call("pulse", auth)
                last = time.monotonic()
            except Exception:
                if time.monotonic() - last > LEASE / 2:
                    lost.set()
                    return

    thread = threading.Thread(target=pulse, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory(dir=args.scratch, prefix="mdc-") as scratch:
            stage = Path(scratch)
            results = stage / "results"
            results.mkdir()
            error = None
            try:
                bundle = stage / "input.zip"
                with bundle.open("wb") as out:
                    client.call("input", auth, destination=out)
                if fingerprint(bundle) != job["digest"]:
                    raise ValueError("Input checksum mismatch")
                unpack(bundle, stage / "source")
                run_job(args, job, stage / "source", results, lost)
            except Exception as exc:
                error = str(exc)
            report = dict(job=job["id"], snapshot=job["digest"], node=args.node,
                          profile=args.profile, error=error)
            (results / "summary.json").write_text(json.dumps(report, indent=2))
            # Retain any unacknowledged result on the worker, including across disconnects.
            archive = args.scratch / ("mdc-result-" + job["id"] + ".zip")
            try:
                pack_results(results, archive)
            except (ValueError, OSError) as exc:
                error = "Result packaging failed: " + str(exc)
                small = stage / "summary-only"
                small.mkdir()
                report["error"] = error
                (small / "summary.json").write_text(json.dumps(report))
                pack_results(small, archive)
            receipt = dict(auth, size=archive.stat().st_size, sha256=fingerprint(archive),
                           ok=error is None, error=error)
            for attempt in range(3):
                try:
                    reply = client.call("finish", receipt, payload=archive)
                    break
                except (RuntimeError, subprocess.TimeoutExpired):
                    if attempt == 2:
                        raise RuntimeError("Delivery unconfirmed. Retained result: " + str(archive))
                    time.sleep(1 + attempt)
            archive.unlink()
            return dict(job=job["id"], **reply)
    finally:
        done.set()
        thread.join(timeout=2)


def work(args):
    if not args.scratch.is_dir():
        raise ValueError("Scratch directory must already exist")
    if args.profile != "demo" and not all((args.runtime, args.device_type, args.xcode_build)):
        raise ValueError("Apple profiles require runtime, device type and Xcode build")
    client = Client(args)
    # One host-user lock even if different queues or scratch directories are selected.
    lockdir = Path.home() / "Library/Caches/mac-dev-cluster" if args.profile != "demo" else args.scratch
    lockdir.mkdir(mode=0o700, exist_ok=True, parents=True)
    with (lockdir / ".mdc-worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Worker already active for this account")
        while True:
            try:
                job = None
                if client.call("pending", {"profile": args.profile}):
                    ready(args)
                    job = client.call("claim", dict(node=args.node, profile=args.profile))
                result = execute(args, client, job) if job else {"state": "idle"}
            except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                if not args.loop:
                    raise
                result = {"state": "paused", "reason": str(exc)}
            print(json.dumps(result), flush=True)
            if not args.loop:
                return
            time.sleep(5)

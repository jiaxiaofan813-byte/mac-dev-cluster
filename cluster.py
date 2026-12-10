#!/usr/bin/env python3
"""Mac Dev Cluster: local submissions, pull workers, no installed services."""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

from bundles import safe_path
from queue_store import Queue
from worker import work


BINARY_SENT = object()


def relay(queue):
    src = sys.stdin.buffer
    req = json.loads(src.readline(65536))
    op = req["op"]
    if op == "pending":
        with queue.db() as db:
            return bool(db.execute("SELECT 1 FROM jobs WHERE state='queued' AND profile=? LIMIT 1",
                                   (req["profile"],)).fetchone())
    if op == "claim":
        return queue.claim(req["node"], req["profile"])
    if op == "pulse":
        return queue.pulse(req)
    if op == "input":
        queue.input(req, sys.stdout.buffer)
        return BINARY_SENT
    if op == "finish":
        return queue.finish(req, src)
    raise ValueError("Unknown worker request")


def submit(args, queue):
    if (args.action == "inspect") != (args.profile == "demo"):
        raise ValueError("Only inspect jobs use the demo profile")
    if args.action != "inspect":
        if not args.project or not args.scheme or args.scheme.startswith("-"):
            raise ValueError("Provide a relative Xcode project/workspace and its shared scheme")
        p = safe_path(args.project)
        if p.suffix not in (".xcodeproj", ".xcworkspace") or not (args.repo / p).is_dir():
            raise ValueError("Missing or unsupported Xcode project/workspace")
        if args.action == "screenshot" and not args.bundle_id:
            raise ValueError("Launch screenshot requires the app's bundle identifier")
    spec = {k: getattr(args, k) for k in ("action", "profile", "project", "scheme", "bundle_id")}
    return queue.submit(args.repo.resolve(), spec)


def demo():
    """Use only disposable folders. The demo does not persist cluster state."""
    script = Path(__file__).resolve()
    with tempfile.TemporaryDirectory(prefix="mac-cluster-demo-") as tmp:
        base = Path(tmp)
        repo = base / "Sample"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        def call(*args):
            return json.loads(subprocess.check_output(
                [sys.executable, str(script), "--state", str(base / "queue"), *map(str, args)]))
        (repo / "screen.txt").write_text("first edit")
        job = call("submit", repo, "--action", "inspect")
        (repo / "screen.txt").write_text("later edit")
        reply = call("work", "--node", "demo-mini", "--scratch", base)
        info = call("status", job["id"])
        import hashlib
        files = json.loads((Path(info["results"]) / "manifest.json").read_text())
        if files["screen.txt"] != hashlib.sha256(b"first edit").hexdigest() or reply["state"] != "succeeded":
            raise RuntimeError("Snapshot verification failed")
        return {"state": "passed", "snapshot_preserved": True, "result_received": True}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path.home() / "Library/Application Support/MacDevCluster")
    cmd = parser.add_subparsers(dest="cmd", required=True)
    s = cmd.add_parser("submit")
    s.add_argument("repo", type=Path)
    s.add_argument("--action", choices=["inspect", "build", "test", "screenshot"], required=True)
    s.add_argument("--profile", default="demo")
    s.add_argument("--project")
    s.add_argument("--scheme")
    s.add_argument("--bundle-id")
    st = cmd.add_parser("status")
    st.add_argument("id", nargs="?")
    wait = cmd.add_parser("wait", help="Wait for one job without resubmitting")
    wait.add_argument("id")
    wait.add_argument("--seconds", type=int, default=120)
    c = cmd.add_parser("cancel")
    c.add_argument("id")
    w = cmd.add_parser("work")
    w.add_argument("--profile", default="demo")
    w.add_argument("--node", default=socket.gethostname())
    w.add_argument("--scratch", type=Path, required=True)
    w.add_argument("--coordinator", help="Existing SSH alias for the mini; omit on the mini")
    w.add_argument("--loop", action="store_true")
    w.add_argument("--runtime")
    w.add_argument("--device-type")
    w.add_argument("--xcode-build")
    w.add_argument("--require-ac", action="store_true")
    w.add_argument("--free-gib", type=int, default=25)
    w.add_argument("--timeout", type=int, default=1200)
    cmd.add_parser("relay", help=argparse.SUPPRESS)
    cmd.add_parser("demo")
    args = parser.parse_args()
    if args.cmd == "demo":
        result = demo()
    elif args.cmd == "work":
        if args.free_gib < 1 or args.timeout < 1:
            raise ValueError("Disk and timeout budgets must be positive")
        args.scratch = args.scratch.resolve()
        work(args)
        return
    else:
        queue = Queue(args.state)
        if args.cmd == "relay":
            result = relay(queue)
            if result is BINARY_SENT:
                return
        elif args.cmd == "submit":
            result = submit(args, queue)
        elif args.cmd in ("status", "wait"):
            result = queue.status(args.id)
            if args.cmd == "wait":
                end = time.monotonic() + args.seconds
                while result["state"] in ("queued", "running") and time.monotonic() < end:
                    time.sleep(min(1, max(0, end - time.monotonic())))
                    result = queue.status(args.id)
            if args.id and result["state"] in ("succeeded", "failed"):
                result["results"] = str(queue.root / "results" / args.id)
        else:
            result = queue.cancel(args.id)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))

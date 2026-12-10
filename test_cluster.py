import concurrent.futures
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import zipfile

from bundles import fingerprint, pack_results, unpack
from queue_store import Queue


class ClusterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.q = Queue(self.base / "queue")
        (self.repo / "file").write_text("old")

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)

    def submit(self):
        return self.q.submit(self.repo, dict(profile="demo", action="inspect"))

    def test_uncommitted_snapshot(self):
        (self.repo / "gone").write_text("remove")
        self.git("add", ".")
        (self.repo / "gone").unlink()
        (self.repo / "file").write_text("latest")
        (self.repo / "新 素材.png").write_bytes(b"asset")
        (self.repo / ".env.local").write_text("fixture")
        job = self.submit()
        (self.repo / "file").write_text("after submit")
        z = self.q.root / "inputs" / (job["snapshot"] + ".zip")
        with zipfile.ZipFile(z) as archive:
            self.assertEqual(set(archive.namelist()), {"file", "新 素材.png"})
            self.assertEqual(archive.read("file"), b"latest")

    def test_simultaneous_claims_and_exclusive_node(self):
        jobs = [self.submit()["id"] for _ in range(3)]
        with concurrent.futures.ThreadPoolExecutor(3) as pool:
            claims = list(pool.map(lambda n: self.q.claim(n, "demo"), ["mini","book","mini"]))
        self.assertEqual({j["id"] for j in claims if j}, set(jobs[:2]))
        self.assertEqual(self.q.status(jobs[2])["state"], "queued")

    def test_offline_node_does_not_block_other_job(self):
        self.submit()
        lease = self.q.claim("book", "demo")
        next_job = self.submit()["id"]
        with self.q.db() as db:
            db.execute("UPDATE jobs SET expires=0 WHERE id=?", (lease["id"],))
        self.assertEqual(self.q.status(lease["id"])["state"], "interrupted")
        self.assertEqual(self.q.claim("mini", "demo")["id"], next_job)
        with self.assertRaises(ValueError):
            self.q.pulse(lease)
        with self.assertRaises(ValueError):
            self.q.finish(lease, io.BytesIO(b""))
        self.assertFalse((self.q.root / "results" / lease["id"]).exists())

    def test_wrong_profile_and_cancel(self):
        job = self.submit()["id"]
        self.assertIsNone(self.q.claim("mini", "iPad"))
        self.assertEqual(self.q.cancel(job)["state"], "cancelled")
        self.assertIsNone(self.q.claim("book", "demo"))

    def test_persistent_queue_checksum_and_ack_retry(self):
        job = self.submit()["id"]
        q = Queue(self.q.root)
        claim = q.claim("mini", "demo")
        src = self.base / "results"
        src.mkdir()
        (src / "log.txt").write_text("test")
        archive = self.base / "out.zip"
        pack_results(src, archive)
        data = archive.read_bytes()
        receipt = dict(claim, ok=False, error="fixture", sha256=fingerprint(archive), size=len(data))
        with self.assertRaises(ValueError):
            q.finish(dict(receipt, sha256="bad"), io.BytesIO(data))
        self.assertEqual(q.status(job)["state"], "running")
        for _ in range(2):
            self.assertEqual(q.finish(receipt, io.BytesIO(data))["state"], "failed")
        self.assertEqual((q.root / "results" / job / "log.txt").read_text(), "test")

    def test_symlink_rejected(self):
        (self.repo / "some-link").symlink_to(self.base)
        with self.assertRaises(ValueError):
            self.submit()

    def test_unsafe_output_rejected(self):
        z = self.base / "bad.zip"
        with zipfile.ZipFile(z, "w") as arc:
            arc.writestr("../unexpected", "test")
        with self.assertRaises(ValueError):
            unpack(z, self.base / "out")
        self.assertFalse((self.base / "unexpected").exists())

    def test_remote_worker_protocol_with_standin_transport(self):
        import os
        import sys
        import shutil
        script = Path(__file__).resolve().with_name("cluster.py")
        installed = self.base / "mac-dev-cluster"
        installed.mkdir()
        for source in script.parent.glob("*.py"):
            shutil.copyfile(source, installed / source.name)
        stub = self.base / "ssh"
        stub.write_text('#!/bin/sh\nfor arg do last="$arg"; done\n'
                        'test "$last" = "python3 mac-dev-cluster/cluster.py relay" || exit 80\n'
                        'exec python3 mac-dev-cluster/cluster.py --state "$TEST_QUEUE" relay\n')
        stub.chmod(0o700)
        job = self.submit()["id"]
        env = dict(os.environ, PATH=str(self.base) + ":" + os.environ["PATH"],
                   TEST_QUEUE=str(self.q.root))
        data = subprocess.check_output([sys.executable, str(script), "work", "--node", "book",
                                        "--coordinator", "mini", "--scratch", str(self.base)],
                                       cwd=self.base, env=env)
        self.assertEqual(json.loads(data)["state"], "succeeded")
        self.assertTrue((self.q.root / "results" / job / "manifest.json").is_file())

    def test_apple_screenshot_sequence_with_fake_tools(self):
        import plistlib
        import threading
        from types import SimpleNamespace
        from unittest.mock import patch
        import apple
        project = self.repo / "Sample.xcodeproj"
        project.mkdir()
        results = self.base / "results"
        results.mkdir()
        products = self.base / "DerivedData/Build/Products/Debug-iphonesimulator/Example.app"
        products.mkdir(parents=True)
        (products / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "dev.example"}))
        cfg = SimpleNamespace(runtime="runtime", device_type="type", timeout=10)
        spec = dict(project=project.name, scheme="Example", action="screenshot", bundle_id="dev.example")
        class Finished:
            returncode = 0
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def poll(self):
                return 0
        with patch.object(apple, "output", side_effect=["fixture-udid", ""]) as metadata, \
                patch.object(apple.subprocess, "Popen", return_value=Finished()) as invoke, \
                patch.object(apple.subprocess, "run") as cleanup, patch.object(apple.time, "sleep"):
            apple.run_job(cfg, dict(spec=spec, id="fixture"), self.repo, results, threading.Event())
        commands = [call.args[0] for call in invoke.call_args_list]
        self.assertIn("id=fixture-udid", commands[2])
        self.assertEqual(commands[3][2:4], ["install", "fixture-udid"])
        self.assertEqual(commands[4][-1], "dev.example")
        self.assertEqual(commands[5][2:5], ["io", "fixture-udid", "screenshot"])
        self.assertEqual(cleanup.call_args.args[0][-2:], ["shutdown", "fixture-udid"])
        self.assertEqual(metadata.call_args.args[-2:], ("delete", "fixture-udid"))

    def test_end_to_end(self):
        script = Path(__file__).with_name("cluster.py")
        data = subprocess.check_output(["python3", str(script), "demo"])
        self.assertEqual(json.loads(data)["state"], "passed")


if __name__ == "__main__":
    unittest.main()

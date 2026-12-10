"""Explicitly opt-in Apple backend. Only a device created for this job may be removed."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time


def output(*args):
    return subprocess.check_output(args, text=True, timeout=30, stderr=subprocess.STDOUT).strip()


def ready(args):
    if args.profile == "demo":
        return
    for root in {Path.home(), args.scratch, Path.home() / "Library/Developer/CoreSimulator/Devices"}:
        if not root.is_dir() or shutil.disk_usage(root).free < args.free_gib * 1024**3:
            raise ValueError("Storage unavailable or below headroom: " + str(root))
    if args.require_ac and "AC Power" not in output("pmset", "-g", "batt"):
        raise ValueError("Waiting for AC power")
    if output("sysctl", "-n", "kern.memorystatus_vm_pressure_level") != "1":
        raise ValueError("Waiting for normal memory pressure")
    if args.xcode_build != output("xcodebuild", "-version").split()[-1]:
        raise ValueError("Xcode build differs from worker profile")
    devices = json.loads(output("xcrun", "simctl", "list", "devices", "-j"))["devices"]
    if any(d["state"] not in ("Shutdown", "Unavailable") for ds in devices.values() for d in ds):
        raise ValueError("A simulator is in use")
    runtimes = json.loads(output("xcrun", "simctl", "list", "runtimes", "-j"))["runtimes"]
    if not any(r["identifier"] == args.runtime and r.get("isAvailable") for r in runtimes):
        raise ValueError("Worker runtime unavailable")
    types = json.loads(output("xcrun", "simctl", "list", "devicetypes", "-j"))["devicetypes"]
    if not any(d["identifier"] == args.device_type for d in types):
        raise ValueError("Worker device type unavailable")


def run_job(args, job, src, results, lease_lost):
    spec = job["spec"]
    if spec["action"] == "inspect":
        from bundles import fingerprint
        manifest = {p.relative_to(src).as_posix(): fingerprint(p)
                    for p in sorted(src.rglob("*")) if p.is_file()}
        (results / "manifest.json").write_text(json.dumps(manifest, indent=2))
        return
    target = src / spec["project"]
    if not target.is_dir():
        raise ValueError("Requested Xcode project missing from snapshot")
    end = time.monotonic() + args.timeout
    derived = src.parent / "DerivedData"
    udid = None

    with (results / "build.log").open("wb") as log:
        def run(command):
            if lease_lost.is_set() or time.monotonic() >= end:
                raise RuntimeError("Lease lost or job deadline exceeded")
            with subprocess.Popen(command, cwd=src, stdout=log, stderr=subprocess.STDOUT,
                                  start_new_session=True) as process:
                try:
                    while process.poll() is None:
                        if lease_lost.is_set() or time.monotonic() >= end:
                            raise RuntimeError("Lease lost or job deadline exceeded")
                        time.sleep(0.3)
                finally:
                    if process.poll() is None:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
                if process.returncode:
                    raise RuntimeError(command[0] + " failed; see build.log")

        try:
            common = ["xcodebuild", "-workspace" if target.suffix == ".xcworkspace" else "-project",
                      str(target), "-scheme", spec["scheme"], "-configuration", "Debug",
                      "-derivedDataPath", str(derived), "-jobs", "2", "-parallel-testing-enabled", "NO"]
            dest = "generic/platform=iOS Simulator"
            if spec["action"] != "build":
                udid = output("xcrun", "simctl", "create", "DevCluster-" + job["id"],
                              args.device_type, args.runtime)
                (results / "device.txt").write_text(udid)
                dest = "id=" + udid
                run(["xcrun", "simctl", "boot", udid])
                run(["xcrun", "simctl", "bootstatus", udid, "-b"])
            run(common + ["-destination", dest, "-resultBundlePath", str(results / "run.xcresult"),
                          "test" if spec["action"] == "test" else "build"])
            if spec["action"] == "screenshot":
                import plistlib
                for app in derived.glob("Build/Products/Debug-iphonesimulator/*.app"):
                    with (app / "Info.plist").open("rb") as f:
                        if plistlib.load(f).get("CFBundleIdentifier") == spec["bundle_id"]:
                            break
                else:
                    raise ValueError("Requested app bundle not found in build products")
                run(["xcrun", "simctl", "install", udid, str(app)])
                run(["xcrun", "simctl", "launch", udid, spec["bundle_id"]])
                time.sleep(2)
                run(["xcrun", "simctl", "io", udid, "screenshot", str(results / "launch.png")])
        finally:
            if udid:
                subprocess.run(["xcrun", "simctl", "shutdown", udid], stdout=log, stderr=log,
                               timeout=30, check=False)
                output("xcrun", "simctl", "delete", udid)

"""Immutable, bounded ZIP bundles for trusted project inputs and test results."""
import hashlib
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import zipfile

LIMIT = 512 * 1024 * 1024
MAX_FILES = 30000
BLOCK_DIRS = {".git", ".ssh", ".aws", ".gnupg", "xcuserdata", "DerivedData",
              ".build", "node_modules", ".swiftpm-security"}
BLOCK_SUFFIX = (".p12", ".pfx", ".p8", ".pem", ".key", ".mobileprovision", ".keychain-db")


def safe_path(name):
    p = PurePosixPath(name)
    if (not name or p.is_absolute() or p.as_posix() != name or ".." in p.parts
            or "\\" in name or any(ord(c) < 32 for c in name)):
        raise ValueError("Unsupported archive path: %r" % name)
    return p


def fingerprint(path):
    h = hashlib.sha256()
    with path.open("rb") as src:
        for block in iter(lambda: src.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def inventory(root):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args])
    if Path(os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\n"))).resolve() != root:
        raise ValueError("Submit the Git working tree root")
    if any(line.startswith(b"160000 ") for line in git("ls-files", "--stage", "-z").split(b"\0")):
        raise ValueError("Submodules require a separate snapshot policy")
    names = git("ls-files", "--cached", "--others", "--exclude-standard", "-z")
    result = {}
    total = 0
    for name in sorted(set(os.fsdecode(names).split("\0")) - {""}):
        p = safe_path(name)
        if (BLOCK_DIRS.intersection(p.parts) or p.name.startswith(".env")
                or p.name in {"id_rsa", "id_ed25519", ".netrc", ".npmrc"}
                or p.name.lower().endswith(BLOCK_SUFFIX)):
            continue
        src = root / p
        if src.resolve() != src:
            raise ValueError("Symlink input needs explicit handling: " + name)
        try:
            s = src.lstat()
        except FileNotFoundError:
            continue  # Tracked deletion
        if not stat.S_ISREG(s.st_mode):
            raise ValueError("Unsupported input: " + name)
        total += s.st_size
        result[name] = (s.st_size, s.st_mode, s.st_mtime_ns, s.st_ctime_ns, s.st_ino)
        if total > LIMIT or len(result) > MAX_FILES:
            raise ValueError("Snapshot exceeds prototype budget")
    return result


def snapshot(root, dest):
    before = inventory(root)
    if not before:
        raise ValueError("Empty project snapshot")
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
        for name, (_, mode, *_) in before.items():
            add_file(z, root / name, name, mode)
    if inventory(root) != before:
        raise ValueError("Workspace changed during snapshot; submit again")
    return fingerprint(dest)


def add_file(z, src, name, mode):
    info = zipfile.ZipInfo(name)
    info.external_attr = (stat.S_IFREG | (0o755 if mode & 0o111 else 0o644)) << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    with src.open("rb") as f, z.open(info, "w") as out:
        shutil.copyfileobj(f, out, 1024 * 1024)


def unpack(archive, dest):
    dest.mkdir(mode=0o700)
    with zipfile.ZipFile(archive) as z:
        infos = z.infolist()
        if len(infos) > MAX_FILES or sum(i.file_size for i in infos) > LIMIT:
            raise ValueError("Archive exceeds prototype budget")
        for i in infos:
            target = dest / safe_path(i.filename)
            mode = i.external_attr >> 16
            if stat.S_IFMT(mode) not in (0, stat.S_IFREG):
                raise ValueError("Unsupported archive entry")
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as out, z.open(i) as src:
                shutil.copyfileobj(src, out, 1024 * 1024)
            target.chmod(0o700 if mode & 0o111 else 0o600)


def pack_results(directory, archive):
    with zipfile.ZipFile(archive, "w") as z:
        total = 0
        for path in sorted(directory.rglob("*")):
            if path.is_symlink():
                raise ValueError("Unexpected symlink in result")
            if path.is_file():
                total += path.stat().st_size
                if total > LIMIT or len(z.filelist) >= MAX_FILES:
                    raise ValueError("Results exceed prototype budget")
                add_file(z, path, path.relative_to(directory).as_posix(), 0o600)

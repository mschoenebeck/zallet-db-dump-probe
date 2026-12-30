"""Native W17 packaging and offline migration. Only use the pinned public fixture."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import sqlite3
import subprocess
import tempfile

import verify_dist
from release_probe import build

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "zallet"
FIXTURES = ROOT / "fixtures"
WALLET = FIXTURES / "qa/rpc-tests/test-wallet/wallet.dat"
CONFIG = FIXTURES / "qa/defaults/zallet/zallet.toml"
PATCH = ROOT / "builder.patch"
TREE = "6eda85f80722484620e8258045bc5c5dd3ca83e9"
REFERENCE = "ddc8afe090b53aef718908ba802f48d39bc66f102423af5a75a3e3ec6f2ccbb7"
ARCH = os.environ["PLATFORM"]
BASE = "debian:bookworm-slim"
SCRATCH_USER = "1000:1000"
SUMMARY = []


def note(message):
    print(f"Diagnostic {ARCH} {message}", flush=True)
    SUMMARY.append(message)


def check(ok, why):
    if not ok:
        raise RuntimeError(why)


def verify(path, digest):
    check(not path.is_symlink() and hashlib.sha256(path.read_bytes()).hexdigest() == digest,
          "Unexpected input " + path.name)


def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()


def prepare():
    check(platform.machine() == {"amd64": "x86_64", "arm64": "aarch64"}[ARCH], "Not native")
    check(git(FIXTURES, "rev-parse", "HEAD") == "4cc2b188991fe15e0dc5a061392d26a905430261",
          "Wrong fixture revision")
    verify(WALLET, "89519ea467e8a3330a7536da313d69fc1265e3bc3341c7909b65889fbbccb34b")
    verify(CONFIG, "52a4bb2133bbaea33d4a2989db09ca1a2ef6244da7ff64cb0b9c6a90b1b1995b")
    verify(PATCH, "e564d4118d955ed940e3982666ce47ddfad0ad2bcaf6b056605171b3a7c34dcc")
    check(git(SRC, "rev-parse", "HEAD") == "43d9c634a4e268e48b34e10e4446491711c7bf40"
          and not git(SRC, "status", "--porcelain"), "Unexpected Zallet checkout")
    first = ROOT / "copyright.patch"
    verify(first, "946bd5c5762f32606e961103ed98587800c811890f08dfd0a02ee07a981b54a8")
    git(SRC, "apply", "--index", "--whitespace=error", first)
    check(git(SRC, "write-tree") == "47219be401c6031740820293672848b728e668fa", "Wrong copyright overlay")
    git(SRC, "apply", "--index", "--whitespace=error", PATCH)
    git(SRC, "diff", "--cached", "--check")
    check(git(SRC, "write-tree") == TREE, "Wrong staged Zallet tree")
    note("Verified public fixture and W17 tree " + TREE)


def configuration():
    # Match the test harness's regtest activation schedule through Ironwood.
    template = CONFIG.read_text()
    marker = '"5437f330:1",'
    check(template.count(marker) == 1, "Missing NU6.2")
    return template.replace(marker, marker + ' "37a5165b:1",') + """
[indexer.read_state_service]
grpc_address = "127.0.0.1:2"
zebra_state_path = "/tmp"
"""


def install(deb, work):
    # No exported layers, credentials, package repositories or release publishing.
    ctx = work / "debian"
    ctx.mkdir()
    shutil.copyfile(deb, ctx / "package.deb")
    (ctx / "Dockerfile").write_text(
        f"FROM {BASE}\nCOPY package.deb /tmp/package.deb\n"
        "RUN dpkg -i /tmp/package.deb && dpkg -s zallet && "
        "test -x /usr/libexec/zallet/db_dump && "
        "wc -c /usr/share/doc/zallet/copyright\n")
    image = "installed-zallet:" + ARCH
    subprocess.run(["docker", "buildx", "build", "--network=none", "--load", "--progress=plain",
                    "--tag", image, ctx], check=True)
    return image


def database(data):
    db = data / "wallet.db"
    check(db.is_file() and not db.is_symlink(), "No wallet database")
    # The scratch image runs as its declared UID 1000, which may differ from the runner.
    if db.stat().st_uid != os.getuid():
        subprocess.run(["sudo", "-n", "chown", "-h", str(os.getuid()), db], check=True)
    conn = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
    try:
        check(conn.execute("PRAGMA quick_check").fetchall() == [("ok",)], "Bad SQLite database")
        rows = conn.execute("SELECT ufvk, has_spend_key FROM accounts WHERE ufvk IS NOT NULL "
                            "ORDER BY ufvk, has_spend_key").fetchall()
        check(len(rows) == 45 and sum(s for _, s in rows) >= 9, "Unexpected fixture accounts")
        # Compare the public fixture's imported accounts across layouts without logging keys.
        return rows
    finally:
        conn.close()


@contextmanager
def wallet_directory(data, user):
    # lock_datadir chmods the bind mount, so its owner must match the container user.
    runner = f"{os.getuid()}:{os.getgid()}"
    data.mkdir(mode=0o700)
    config = data / "zallet.toml"
    config.write_text(configuration())
    config.chmod(0o600)
    try:
        if user != runner:
            subprocess.run(["sudo", "-n", "chown", "-h", "--", user, config, data], check=True)
        info = data.stat()
        owner = f"{info.st_uid}:{info.st_gid}"
        mode = info.st_mode & 0o7777
        note(f"{data.name} runner={runner} container={user} /data owner={owner} mode={mode:04o}")
        check(owner == user and mode == 0o700, "Unexpected /data owner or permissions")
        yield
    finally:
        if user != runner:
            # Regain access for the read-only database check and temporary directory cleanup.
            subprocess.run(["sudo", "-n", "chown", "-h", "--", runner, data], check=True)


def diagnostic(stderr):
    # Emit only fixed labels, never a substring supplied by the wallet.
    for marker, label in ((b"Failed to restrict permissions on", "restrict-permissions"),
                          (b"Failed to create a lockfile", "create-lockfile"),
                          (b"Operation not permitted", "EPERM"),
                          (b"Permission denied", "EACCES"),
                          (b"Read-only file system", "EROFS")):
        if marker in stderr:
            return label
    return "unclassified"


def exercise(work, label, image, binary, helper, mounts=(), search="/empty", override=False):
    data = work / label
    common = ["docker", "run", "--rm", "--network=none", "--read-only", "--log-driver=none",
              "--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777", "-e", "PATH=" + search,
              "-e", "HOME=/data", "-e", "LANG=C", "-v", f"{data}:/data:rw",
              "-v", f"{WALLET}:/wallet.dat:ro"]
    for host, path in mounts:
        common.extend(["-v", f"{host}:{path}:ro"])
    user = SCRATCH_USER
    if binary:
        user = f"{os.getuid()}:{os.getgid()}"
        common.extend(["--user", user])

    def run(stage, args, entry=binary, missing=False):
        # Never print wallet output, diagnostics, environment or generated identity.
        cmd = common + (["--entrypoint", entry] if entry else []) + [image, *args]
        try:
            p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=300)
        except subprocess.TimeoutExpired:
            raise RuntimeError(stage + " timed out") from None
        if missing:
            check(p.returncode == 1 and b"command line utility was not found" in p.stderr
                  and b"db_dump" in p.stderr, f"{stage} expected missing helper, exit={p.returncode}")
        else:
            check(p.returncode == 0, f"{stage} exit={p.returncode} stderr_bytes={len(p.stderr)} "
                  f"diagnostic={diagnostic(p.stderr)}")
        return p

    args = ["-d=/data", "migrate-zcashd-wallet", "--path", "/wallet.dat", "--no-scan",
            "--allow-warnings", "--this-is-beta-code-and-you-will-need-to-redo-the-migration-later"]
    if override:
        args += ["--zcashd-install-dir", "/absent"]
    negative = override or label == "missing"
    with wallet_directory(data, user):
        if helper:
            version = run("helper version", ["-V"], helper)
            check(b"Berkeley DB 6.2.23:" in version.stdout + version.stderr, "Wrong helper")
            dump = run("direct helper", ["/wallet.dat"], helper)
            check(not dump.stderr and len(dump.stdout) == 4638395
                  and hashlib.sha256(dump.stdout).hexdigest() == REFERENCE, "Wrong dump")
            note(f"{label} helper matches all 4,638,395 reference bytes")
        for stage in ("generate-encryption-identity", "init-wallet-encryption"):
            run(stage, ["-d=/data", stage])
        run("migration", args, missing=negative)
    if negative:
        note(label + " rejected with the expected missing-helper diagnostic")
        return None
    rows = database(data)
    note(f"{label} offline migration passed, accounts with UFVK={len(rows)}")
    return rows


def checks(work, portable, deb, scratch):
    failures = []
    results = {}

    def attempt(label, operation, *args):
        try:
            return operation(*args)
        except Exception as exc:
            note(f"FAIL {label} {type(exc).__name__} {str(exc)[:160]}")
            failures.append(label)

    def test(label, *args):
        results[label] = attempt(label, exercise, work, label, *args)

    def inspect_image():
        meta = json.loads(subprocess.check_output(["docker", "image", "inspect", scratch]))[0]
        check(meta["Architecture"] == ARCH and meta["Config"]["User"] == SCRATCH_USER
              and meta["Config"]["Entrypoint"] == ["zallet"], "Wrong scratch metadata")

    attempt("metadata", inspect_image)
    # Use the actual entrypoint. Only the launcher directory is on PATH.
    test("scratch", scratch, None, "/usr/local/libexec/zallet/db_dump", (), "/usr/local/bin")
    installed = attempt("dpkg", install, deb, work)
    if installed:
        test("deb", installed, "/usr/bin/zallet", "/usr/libexec/zallet/db_dump")
    # Unpack under a directory called bin to catch overbroad prefix detection.
    bundle = [(portable, "/portable/bin")]
    bare = [(portable / name, "/portable/bin/" + name) for name in ("zallet", "zallet-zebra")]
    launcher = "/portable/bin/zallet"
    test("tar", BASE, launcher, "/portable/bin/libexec/zallet/db_dump", bundle)
    test("missing", BASE, launcher, None, bare)
    test("override", BASE, launcher, None, bundle, "/empty", True)
    test("fallback", BASE, launcher, None, bare + [(portable / "libexec/zallet", "/fallback")],
         "/fallback")
    if installed:
        attempt("distribution", verify_dist.inspect, SRC, work, ARCH, portable, deb,
                scratch, installed, WALLET, REFERENCE, note)
    check(not failures, "Failed cases " + ", ".join(failures))
    check(all(results[k] == results["tar"] for k in ("scratch", "deb", "fallback")),
          "Account or spending-key flag mismatch across installations")
    note("PASS three layouts, two negative controls and explicit PATH fallback agree")


def main():
    try:
        prepare()
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            portable, deb, scratch = build(ROOT, SRC, work, ARCH)
            checks(work, portable, deb, scratch)
    finally:
        if "GITHUB_STEP_SUMMARY" in os.environ:
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as output:
                output.write("### Diagnostic " + ARCH + "\n\n```text\n" + "\n".join(SUMMARY) + "\n```\n")


if __name__ == "__main__":
    main()

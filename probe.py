"""One-off check for https://github.com/zcash/zallet/issues/1059. CI only."""
import hashlib
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import stat
import tempfile

ROOT = Path.cwd()
SRC = ROOT / "zallet"
FIXTURE = ROOT / "fixtures/qa/rpc-tests/test-wallet/wallet.dat"
ZALLET = "2cc5998a7de9751f3a04fe067dd90ed0be80617c"
ZIT = "4cc2b188991fe15e0dc5a061392d26a905430261"
ARCH = os.environ["PLATFORM"]
MACHINE, ELF = {"amd64": ("x86_64", "Advanced Micro Devices X86-64"),
                "arm64": ("aarch64", "AArch64")}[ARCH]
PATCH = ROOT / "builder.patch"
PATCH_SHA = "d52f5ed3d764700b3384bdf9f8caa0caa81fb432e82d5ebca8fc0f1333b72f51"
REFERENCE = "ddc8afe090b53aef718908ba802f48d39bc66f102423af5a75a3e3ec6f2ccbb7"
FAILURES = []
PREFIX = "DBDUMP " + ARCH + " "
STEPS = []


def note(message):
    print(PREFIX + message, flush=True)
    STEPS.append(message)


def require(ok, why):
    if not ok:
        raise RuntimeError(why)


def run(*args, cwd=ROOT, capture=False):
    proc = subprocess.run(args, cwd=cwd, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None)
    return proc.stdout.strip() if capture else None


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def attempt(label, fn, *args):
    # Keep independent cases running even if a build or an invocation fails.
    try:
        return fn(*args)
    except Exception as exc:
        note(f"FAIL {label}: {type(exc).__name__} {str(exc)[:300]}")
        FAILURES.append(label)


def apply_patch():
    digest = sha256(PATCH.read_bytes())
    note("Zallet builder patch sha256=" + digest)
    require(digest == PATCH_SHA, "Wrong patch")
    require(not run("git", "status", "--porcelain", cwd=SRC, capture=True), "Dirty Zallet checkout")
    # Stage new files too. Nix only includes files tracked by Git.
    run("git", "apply", "--index", "--whitespace=error", PATCH, cwd=SRC)
    run("git", "diff", "--cached", "--check", cwd=SRC)
    run("git", "diff", "--cached", "--stat", cwd=SRC)


def check_binaries(directory):
    for name in ("zallet", "zallet-zebra"):
        binary = directory / name
        require(binary.is_file() and os.access(binary, os.X_OK), "Missing executable " + name)
    note("Launcher and backend present and executable")


def stagex(dest, rebuild):
    if rebuild:
        # Invalidate COPY . . while keeping the same BuildKit cache mounts.
        # .dockerignore includes tools/. No Cargo input or recipe changes.
        with (SRC / "tools/.w7-rebuild").open("x") as marker:
            marker.write("second build")
    run("docker", "buildx", "build", "--platform", "linux/amd64", "--progress=plain",
        "--file", "Dockerfile.stagex", "--target", "export",
        "--output", "type=local,dest=" + str(dest), ".", cwd=SRC)
    check_binaries(dest)
    return dest / "usr/local/libexec/zallet/db_dump"


def nix():
    run("nix", "build", ".#zallet", "--no-update-lock-file", "--print-build-logs", cwd=SRC)
    result = SRC / "result"
    check_binaries(result / "bin")
    backend = (result / "bin/zallet-zebra").resolve(strict=True)
    helper = (result / "libexec/zallet/db_dump").resolve(strict=True)
    require(helper == backend.parent.parent / "libexec/zallet/db_dump",
            "Helper does not belong to the installed backend")
    note("Nix result resolves to the backend's own helper after fixups")
    return helper


def inspect_elf(binary):
    header = run("readelf", "-hW", binary, capture=True)
    program = run("readelf", "-lW", binary, capture=True)
    dynamic = run("readelf", "-dW", binary, capture=True)
    machine = re.search(r"Machine:\s*(.+)", header).group(1).strip()
    note("ELF machine: " + machine)
    require(machine == ELF and "ELF64" in header, "WRONG_ARCH: expected " + ELF)
    deps = [s.strip() for s in (program + "\n" + dynamic).splitlines()
            if "INTERP" in s or "program interpreter" in s or "(NEEDED)" in s]
    if deps:
        note("DYNAMIC: " + " | ".join(deps))
        raise RuntimeError("Helper requires a loader or shared libraries")
    note("ELF has no PT_INTERP or DT_NEEDED")


def invoke(cmd, cwd, timeout):
    # Never forward helper output to the log, including partial output on timeout.
    try:
        result = subprocess.run(cmd, cwd=cwd, capture_output=True, timeout=timeout)
        return result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired as exc:
        return "timeout", exc.stdout or b"", exc.stderr or b""
    except OSError as exc:
        return f"errno-{exc.errno}", b"", b""


def version(label, cmd, cwd):
    code, out, err = invoke(cmd + ["-V"], cwd, 60)
    expected = bool(re.search(rb"\b6\.2\.23\b", out + b"\n" + err))
    note(f"{label} -V exit={code} stdout_bytes={len(out)} stderr_bytes={len(err)} "
         f"version_6.2.23={expected}")
    require(code == 0 and expected, "Version check failed")


def dump(label, cmd, cwd):
    code, out, err = invoke(cmd, cwd, 120)
    lines = out.splitlines()
    headers, ends = lines.count(b"HEADER=END"), lines.count(b"DATA=END")
    start = lines.index(b"HEADER=END") + 1 if headers else 0
    stop = lines.index(b"DATA=END") if ends else len(lines)
    framed = headers == ends == 1 and start <= stop == len(lines) - 1
    rows = lines[start:stop]
    pairs, odd = divmod(len(rows), 2)
    malformed = sum(re.fullmatch(rb" (?:[0-9a-fA-F]{2})*", row) is None for row in rows)
    distinct = len(set(rows[::2]))
    digest = sha256(out)
    match = len(out) == 4638395 and digest == REFERENCE
    note(f"{label} exit={code} stdout_bytes={len(out)} stderr_bytes={len(err)} "
         f"stdout_sha256={digest} headers={headers} ends={ends} framed={framed} "
         f"rows={len(rows)} pairs={pairs} unique_keys={distinct} odd_tail={odd} malformed={malformed} "
         f"reference_match={match}")
    require(code == 0 and not err and framed and pairs == distinct == 3467 and not odd and not malformed and match,
            "Expected 3467 complete pairs and exact W4 control bytes")


def exercise(label, cmd, wallet, cwd):
    attempt(label + " -V", version, label, cmd, cwd)
    for i in (1, 2):
        case = f"{label} run={i}"
        attempt(case, dump, case, cmd + [wallet], cwd)


def scratch(label, ctx):
    (ctx / "Dockerfile").write_text(
        'FROM scratch\nCOPY db_dump wallet.dat /\nUSER 1000:1000\nENTRYPOINT ["/db_dump"]\n')
    tag = "dbdump-local:" + label
    run("docker", "build", "--network=none", "-t", tag, ".", cwd=ctx)
    cmd = ["docker", "run", "--rm", "--network=none", "--read-only", "--cap-drop=ALL",
           "--security-opt=no-new-privileges", "--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777",
           "--workdir=/tmp", tag]
    exercise(label + " scratch", cmd, "/wallet.dat", ctx)


def helper(label, binary, ctx):
    require(binary.is_file() and not binary.is_symlink(), "Missing regular helper")
    mode = stat.S_IMODE(binary.stat().st_mode)
    digest = sha256(binary.read_bytes())
    note(f"{label} mode={mode:04o} sha256={digest}")
    require(mode == (0o755 if ARCH == "amd64" else 0o555), "Unexpected installed mode")
    inspect_elf(binary)
    ctx.mkdir()
    shutil.copyfile(binary, ctx / "db_dump")
    (ctx / "db_dump").chmod(mode)
    shutil.copyfile(FIXTURE, ctx / "wallet.dat")
    (ctx / "wallet.dat").chmod(0o444)
    exercise(label + " host", [ctx / "db_dump"], ctx / "wallet.dat", ctx)
    attempt(label + " scratch build", scratch, label, ctx)


def check_exports(root):
    note(f"Reference stdout_bytes=4638395 sha256={REFERENCE} pairs=3467")
    if ARCH == "amd64":
        for label, rebuild in (("stagex", False), ("stagex-rebuild", True)):
            note("Building " + label)
            binary = stagex(root / (label + "-export"), rebuild)
            attempt(label, helper, label, binary, root / label)
    else:
        helper("nix", nix(), root / "nix")


def main():
    phase = "preflight"
    try:
        note("Zallet " + ZALLET + " / fixture " + ZIT)
        require(platform.machine() == MACHINE, "Expected native " + MACHINE)
        for path, sha in [(SRC, ZALLET), (ROOT / "fixtures", ZIT)]:
            require(run("git", "rev-parse", "HEAD", cwd=path, capture=True) == sha, "Wrong checkout")
        require(run("git", "hash-object", FIXTURE, cwd=ROOT / "fixtures", capture=True)
                == "76ff2abafa22ad402b1272ac7ee5acd006b90cf5", "Unexpected fixture bytes")
        run("readelf", "--version")
        phase = "patch"
        apply_patch()
        phase = "builder export and helper checks"
        with tempfile.TemporaryDirectory() as d:
            check_exports(Path(d))
        require(not FAILURES, "Failed checks: " + ", ".join(FAILURES))
        note("PASS: each exported helper matched twice on the host and twice in scratch")
    except Exception as exc:
        note("STOP at " + phase + ": " + str(exc)[:400])
        raise
    finally:
        if "GITHUB_STEP_SUMMARY" in os.environ:
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fp:
                fp.write("### " + ARCH + "\n\n```text\n" + "\n".join(STEPS) + "\n```\n")


if __name__ == "__main__":
    main()

"""One-off check for https://github.com/zcash/zallet/issues/1059. CI only."""
import hashlib
import io
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import stat
import tarfile
import tempfile
import tomllib
import urllib.request

ROOT = Path.cwd()
SRC = ROOT / "zallet"
FIXTURE = ROOT / "fixtures/qa/rpc-tests/test-wallet/wallet.dat"
ZALLET = "2cc5998a7de9751f3a04fe067dd90ed0be80617c"
ZIT = "4cc2b188991fe15e0dc5a061392d26a905430261"
ARCH = os.environ["PLATFORM"]
MACHINE, ELF = {"amd64": ("x86_64", "Advanced Micro Devices X86-64"),
                "arm64": ("aarch64", "AArch64")}[ARCH]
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


def prepare(ctx):
    lock = tomllib.loads((SRC / "backends/zebra/Cargo.lock").read_text())
    packages = [p for p in lock["package"] if p["name"] == "zewif-zcashd"]
    require(len(packages) == 1 and packages[0]["version"] == "0.1.0-rc.9"
            and packages[0]["source"] == "registry+https://github.com/rust-lang/crates.io-index",
            "Unexpected zewif-zcashd lock entry")
    package = packages[0]
    name = "zewif-zcashd-" + package["version"]
    with urllib.request.urlopen(f"https://static.crates.io/crates/zewif-zcashd/{name}.crate",
                                timeout=90) as response:
        crate = response.read()
    require(sha256(crate) == package["checksum"], "Crate checksum mismatch")
    note(name + " locked sha256: " + package["checksum"])
    with tarfile.open(fileobj=io.BytesIO(crate), mode="r:gz") as archive:
        source = archive.extractfile(name + "/vendor/db-6.2.23-stripped.tar.gz").read()
    require(sha256(source) == "1a68ef6361f045adc66c9b69d4b28faa50f0ead0e2f6e64a95322610f094ef1b",
            "Vendored Berkeley DB checksum mismatch")
    note("vendored archive sha256: " + sha256(source))
    ctx.mkdir()
    (ctx / "bdb.tar.gz").write_bytes(source)
    (ctx / "build.sh").write_text(RECIPE)
    if ARCH == "amd64":
        recipe = (SRC / "Dockerfile.stagex").read_text()
        pallet, = re.findall(r"^FROM stagex/pallet-rust:\S+@sha256:[0-9a-f]{64} AS pallet-rust$",
                             recipe, re.MULTILINE)
        (ctx / "Dockerfile").write_text(pallet + STAGEX)
    else:
        # A standalone path flake includes our inputs without touching the Git checkout.
        flake = (SRC / "flake.nix").read_text()
        anchor = "        packages.default = zallet;"
        require(flake.count(anchor) == 1, "Unexpected release flake")
        (ctx / "flake.nix").write_text(flake.replace(anchor, anchor + NIX))
        shutil.copyfile(SRC / "flake.lock", ctx / "flake.lock")


# Mirror rc.9's configure options. Pass Libtool's static option only to make.
RECIPE = r"""set -eu
tar -xzf "$1"
cd db-6.2.23/build_unix
CFLAGS="-Wno-error=incompatible-pointer-types -Wno-error=int-conversion" \
    ../dist/configure --disable-shared --enable-static --disable-heap \
    --disable-verify --disable-statistics --disable-replication \
    --disable-cryptography --disable-partition
make db_dump LDFLAGS=-all-static
mkdir -p "$out/libexec/zallet"
install -m 0755 db_dump "$out/libexec/zallet/db_dump"
"""

STAGEX = """
FROM stagex/core-make:4.4@sha256:a47d8f67f8fd74905f724fdc5f0d18e29df96391751754947bdeaba9bef8f7d8 AS make
FROM pallet-rust AS builder
COPY --from=make . /
WORKDIR /build
COPY bdb.tar.gz build.sh ./
ENV SOURCE_DATE_EPOCH=1
RUN --network=none CC="clang -target x86_64-unknown-linux-musl -fuse-ld=lld" out=/out sh build.sh bdb.tar.gz
FROM scratch
COPY --from=builder /out/ /
"""

NIX = """
        packages.db_dump = pkgs.pkgsMusl.clangStdenv.mkDerivation {
          name = "zallet-db-dump";
          dontUnpack = true;
          dontConfigure = true;
          dontInstall = true;
          buildPhase = ''
            CC="${clangCC}/bin/cc" sh ${./build.sh} ${./bdb.tar.gz}
          '';
        };
"""


def build(ctx, dest):
    if ARCH == "amd64":
        run("docker", "buildx", "build", "--platform", "linux/amd64", "--progress=plain",
            "--output", "type=local,dest=" + str(dest), ".", cwd=ctx)
        out = dest
    else:
        target = "path:" + str(ctx) + "#db_dump"
        try:
            out = Path(run("nix", "build", target, "--no-update-lock-file", "--print-build-logs",
                           "--no-link", "--print-out-paths", capture=True))
        except subprocess.CalledProcessError:
            subprocess.run(["nix", "log", target])
            raise
        note("Nix output after fixup: " + str(out))
    binary = out / "libexec/zallet/db_dump"
    require(binary.is_file() and not binary.is_symlink(), "Missing regular helper")
    mode = stat.S_IMODE(binary.stat().st_mode)
    note(f"output mode {mode:04o}, sha256: " + sha256(binary.read_bytes()))
    # Nix canonicalizes executable files to read-only in the store.
    require(mode == (0o755 if ARCH == "amd64" else 0o555), "Unexpected executable mode")
    return binary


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


def record_count(data):
    lines = data.splitlines()
    require(b"HEADER=END" in lines and lines[-1] == b"DATA=END", "Unexpected dump framing")
    rows = lines[lines.index(b"HEADER=END") + 1:-1]
    require(len(rows) == 2 * 3467, "Expected exactly 3467 complete key/value pairs")
    require(all(re.fullmatch(rb" (?:[0-9a-fA-F]{2})*", row) for row in rows),
            "Unexpected dump record encoding")
    return len(rows) // 2


def exercise(binary, ctx):
    ctx.mkdir()
    shutil.copyfile(binary, ctx / "db_dump")
    (ctx / "db_dump").chmod(0o755)
    shutil.copyfile(FIXTURE, ctx / "wallet.dat")
    (ctx / "wallet.dat").chmod(0o444)
    (ctx / "Dockerfile").write_text(
        'FROM scratch\nCOPY db_dump wallet.dat /\nUSER 1000:1000\nENTRYPOINT ["/db_dump"]\n')
    tag = "dbdump-local:probe"
    run("docker", "build", "--network=none", "-t", tag, ".", cwd=ctx)
    cmd = ["docker", "run", "--rm", "--network=none", "--read-only", "--cap-drop=ALL",
           "--security-opt=no-new-privileges", "--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777",
           "--workdir=/tmp", tag]
    version = subprocess.run(cmd + ["-V"], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, timeout=60)
    require(version.returncode == 0, "EXECUTION_FAILED: db_dump -V in scratch")
    require(re.search(rb"\b6\.2\.23\b", version.stdout), "Unexpected Berkeley DB version")
    note("scratch -V: Berkeley DB 6.2.23")
    dump = subprocess.run(cmd + ["/wallet.dat"], stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=120)
    require(dump.returncode == 0, "FIXTURE_FAILED: db_dump returned " + str(dump.returncode))
    pairs = record_count(dump.stdout)
    digest = sha256(dump.stdout)
    note("public fixture stdout sha256: " + digest)
    require(digest == "ddc8afe090b53aef718908ba802f48d39bc66f102423af5a75a3e3ec6f2ccbb7",
            "Dump differs from the W4 Debian control")
    note("PASS: scratch read public wallet.dat, %d pairs" % pairs)


def main():
    phase = "preflight"
    try:
        note("Zallet " + ZALLET + " / fixture " + ZIT)
        require(platform.machine() == MACHINE, "Expected native " + MACHINE)
        for path, sha in [(SRC, ZALLET), (ROOT / "fixtures", ZIT)]:
            require(run("git", "rev-parse", "HEAD", cwd=path, capture=True) == sha, "Wrong checkout")
        require(run("git", "hash-object", FIXTURE, cwd=ROOT / "fixtures", capture=True)
                == "76ff2abafa22ad402b1272ac7ee5acd006b90cf5", "Unexpected fixture bytes")
        run("docker", "version", "--format", "{{.Server.Version}}")
        run("readelf", "--version")
        with tempfile.TemporaryDirectory() as d:
            ctx = Path(d) / "inputs"
            phase = "verify source"
            prepare(ctx)
            phase = "first standalone build"
            note(phase)
            first = build(ctx, Path(d) / "first")
            digest = sha256(first.read_bytes())
            phase = "warm cache lookup"
            note(phase + " (same inputs, no forced rebuild)")
            binary = build(ctx, Path(d) / "warm")
            require(sha256(binary.read_bytes()) == digest, "Warm helper differs")
            note("Warm lookup returned identical helper bytes")
            phase = "ELF check"
            inspect_elf(binary)
            phase = "scratch execution"
            exercise(binary, Path(d) / "minimal")
    except Exception as exc:
        note("STOP at " + phase + ": " + str(exc)[:400])
        raise
    finally:
        if "GITHUB_STEP_SUMMARY" in os.environ:
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fp:
                fp.write("### " + ARCH + "\n\n```text\n" + "\n".join(STEPS) + "\n```\n")


if __name__ == "__main__":
    main()

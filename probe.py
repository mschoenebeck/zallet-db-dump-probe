"""One-off check for https://github.com/zcash/zallet/issues/1059. CI only."""
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path.cwd()
SRC = ROOT / "zallet"
FIXTURE = ROOT / "fixtures/qa/rpc-tests/test-wallet/wallet.dat"
ZALLET = "2cc5998a7de9751f3a04fe067dd90ed0be80617c"
ZIT = "4cc2b188991fe15e0dc5a061392d26a905430261"
ARCH = os.environ["PLATFORM"]
MACHINE, ELF = {"amd64": ("x86_64", "Advanced Micro Devices X86-64"),
                "arm64": ("aarch64", "AArch64")}[ARCH]
TRIPLE = MACHINE + "-unknown-linux-musl"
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


def replace_once(s, before, after):
    require(s.count(before) == 1, "Unexpected release recipe at instrumentation point")
    return s.replace(before, after)


# Copy candidate outputs while Cargo's target is still accessible. Match the
# active candidate against the backend Cargo JSON on the host, never by order.
CAPTURE = """
set -eu
mkdir -p "$dest"
cp "$log" "$dest/cargo.json"
(command -v make || echo unavailable) > "$dest/make.txt"
cd "$build_root"
for d in zewif-zcashd-*; do
    [ -d "$d/out" ] || continue
    mkdir -p "$dest/$d"
    for f in output stderr out/db_dump out/dbdump-cc.txt; do
        if [ -f "$d/$f" ]; then cp "$d/$f" "$dest/$d/"; fi
    done
done
"""


# build.rs replaces CFLAGS. Select the compiler inside BDB's configure,
# and put -static behind the compiler driver so libtool cannot consume it.
def bdb_site(wrapper):
    # BDB's configure accepts a single site path. Chain the original first.
    return f"""if [ -f "$DBDUMP_OLD_SITE" ]; then
    case "$DBDUMP_OLD_SITE" in
        /*) . "$DBDUMP_OLD_SITE" || return 1 ;;
        *)  . "./$DBDUMP_OLD_SITE" || return 1 ;;
    esac
fi
if [ "$CARGO_PKG_NAME" = zewif-zcashd ] &&
   [ "$CARGO_PKG_VERSION" = 0.1.0-rc.9 ] &&
   [ "$(pwd)" = "$OUT_DIR/db-6.2.23/build_unix" ]; then
    CC="{wrapper}"
fi
"""


def bdb_cc(command):
    return f"""printf '%s\\n' '{command}' > "$OUT_DIR/dbdump-cc.txt" || exit 1
exec {command} "$@"
"""


def stage_recipe(original):
    # Keep the original fetch and backend install. Stop before the unrelated
    # launcher install. Use an isolated target-cache ID on the hosted runner.
    first = "    && cargo install " + chr(92)
    require(original.count(first) == 1, "Unexpected StageX command list")
    s = original.split(first)[0]
    s = replace_once(s, "FROM pallet-rust AS builder",
                     "FROM stagex/core-make:4.4@sha256:"
                     "a47d8f67f8fd74905f724fdc5f0d18e29df96391751754947bdeaba9bef8f7d8 AS make\n"
                     "FROM pallet-rust AS builder\n"
                     "COPY --from=make . /")
    scripts = (
        "COPY --chmod=0755 <<'PROBE_CC' /tmp/dbdump-cc\n#!/bin/sh\n"
        + bdb_cc("clang -target x86_64-unknown-linux-musl -static -fuse-ld=lld")
        + "PROBE_CC\nCOPY <<'PROBE_SITE' /tmp/dbdump.site\n"
        + bdb_site("/tmp/dbdump-cc") + "PROBE_SITE\n"
    )
    s = replace_once(s, "WORKDIR /usr/src/zallet", scripts + "WORKDIR /usr/src/zallet")
    s = replace_once(s, "type=cache,target=/usr/src/zallet/target",
                     "type=cache,id=dbdump-static-v1,target=/usr/src/zallet/target")
    s = replace_once(s, "    cargo install " + chr(92),
                     '    export DBDUMP_OLD_SITE="${CONFIG_SITE-}" CONFIG_SITE=/tmp/dbdump.site && ' + chr(92) + '\n'
                     "    cargo install --message-format=json-render-diagnostics " + chr(92))
    # The retained last line already ends in a continuation.
    s += '        > /tmp/backend.json && ( ' + chr(92) + '\n'
    body = ('dest=/probe; log=/tmp/backend.json; '
            'build_root="/usr/src/zallet/target/$TARGET_ARCH/release/build"; '
            + CAPTURE.strip().replace('do\n', 'do ').replace('\n', '; ') + ' )')
    return s + '        ' + body + '\nFROM scratch AS diagnostic\nCOPY --from=builder /probe/ /\n'


def nix_recipe(original):
    anchor = 'cp target/${muslTarget}/release/${binName} $out/bin/${binName}'
    # The existing postPatch runs for both crane's cached dependency build
    # and the final backend.
    clang = "        clangCC = pkgs.pkgsMusl.clangStdenv.cc;"
    helpers = (
        "\n        dbdumpCC = pkgs.writeShellScript \"dbdump-cc\" ''\n"
        + bdb_cc("${clangCC}/bin/cc -static")
        + "        '';\n        dbdumpSite = pkgs.writeText \"dbdump.site\" ''\n"
        + bdb_site("${dbdumpCC}") + "        '';"
    )
    original = replace_once(original, clang, clang + helpers)
    patch = "            cp Cargo.lock ${manifestDir}/Cargo.lock"
    original = replace_once(original, patch, patch +
                            "\n            export DBDUMP_OLD_SITE=\"''${CONFIG_SITE-}\" CONFIG_SITE=${dbdumpSite}")
    # Preserve unmodified helper bytes inside gzip before Nix fixup hooks.
    extra = """
            (
              dest="$TMPDIR/dbdump-probe"
              log="$cargoBuildLog"
              build_root="$PWD/target/${muslTarget}/release/build"
""" + CAPTURE + """
              tar -czf "$out/probe.tar.gz" -C "$dest" .
            )
"""
    return replace_once(original, anchor, anchor + extra)


def collect(dest):
    if ARCH == "amd64":
        f = SRC / "Dockerfile.stagex"
        f.write_text(stage_recipe(f.read_text()))
        run("docker", "buildx", "build", "--platform", "linux/amd64", "--progress=plain",
            "--file", f, "--target", "diagnostic", "--output", "type=local,dest=" + str(dest),
            ".", cwd=SRC)
    else:
        f = SRC / "flake.nix"
        f.write_text(nix_recipe(f.read_text()))
        run("nix", "build", ".#zallet-zebra", "--no-update-lock-file", "--print-build-logs",
            cwd=SRC)
        with tarfile.open(SRC / "result/probe.tar.gz") as archive:
            archive.extractall(dest, filter="data")


def select(dest):
    note("make in capture phase: " + (dest / "make.txt").read_text().strip())
    matches = set()
    with (dest / "cargo.json").open() as log:
        for line in log:
            if not line.lstrip().startswith("{"):
                continue
            obj = json.loads(line)
            if obj.get("reason") != "build-script-executed":
                continue
            if not obj["package_id"].endswith("#zewif-zcashd@0.1.0-rc.9"):
                continue
            out = Path(obj["out_dir"])
            if out.name == "out" and out.parent.parent.parts[-3:] == (TRIPLE, "release", "build"):
                matches.add(out.parent.name)
    require(len(matches) == 1, "INCONCLUSIVE: active backend build-script record count " + str(len(matches)))
    name = matches.pop()
    require(re.fullmatch(r"zewif-zcashd-[0-9a-f]+", name), "Unexpected Cargo directory")
    base = dest / name
    note("active Cargo output: " + name)
    require((base / "output").is_file(), "INCONCLUSIVE: active build-script output was not captured")
    messages = (base / "output").read_text(errors="replace")
    for line in messages.splitlines():
        if "warning=" in line or "DB_DUMP_PATH" in line:
            note("build.rs: " + line[:400])
    binary = base / "db_dump"
    if not binary.is_file():
        note("MISSING: no out/db_dump for this backend")
        for line in messages.splitlines()[-15:]:
            print("build-script | " + line[:350])
        raise RuntimeError("No helper at the active output path")
    require(os.access(binary, os.X_OK), "NON_EXECUTABLE: helper has no execute permission")
    marker = base / "dbdump-cc.txt"
    require(marker.is_file(), "INCONCLUSIVE: BDB compiler wrapper was not observed")
    note("BDB compiler invoked: " + marker.read_text().strip())
    return binary


def inspect_elf(binary):
    note("sha256: " + hashlib.sha256(binary.read_bytes()).hexdigest())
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
    require(rows and len(rows) % 2 == 0, "Expected complete key/value pairs")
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
    note("scratch -V: " + version.stdout.decode(errors="replace").strip()[:160])
    require(b"6.2.23" in version.stdout, "Unexpected Berkeley DB version")
    dump = subprocess.run(cmd + ["/wallet.dat"], stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=120)
    if dump.returncode:
        note("fixture error: " + dump.stderr.decode(errors="replace")[:300])
        raise RuntimeError("FIXTURE_FAILED: db_dump returned " + str(dump.returncode))
    note("PASS: scratch read public wallet.dat, %d pairs" % record_count(dump.stdout))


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
            dest = Path(d) / "evidence"
            phase = "backend build and capture"
            collect(dest)
            phase = "active Cargo output"
            binary = select(dest)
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

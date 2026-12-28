"""One-off check for https://github.com/zcash/zallet/issues/1059. CI only."""
import gzip
import hashlib
import io
import json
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
ARCH, MACHINE, ELF = "arm64", "aarch64", "AArch64"
TRIPLE = MACHINE + "-unknown-linux-musl"
REFERENCE = "ddc8afe090b53aef718908ba802f48d39bc66f102423af5a75a3e3ec6f2ccbb7"
HISTORICAL = {
    "w5-post": "1b9e88de034c4fa8613169c5404092b5b6b78c06b55ade0483b3f06436e889e1",
    "w3-backend": "38d82abbddb639a3fcd27c862f27002e3dea67b81030c304510a2444061fd295",
}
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

NIX = """
        packages.db_dump = pkgs.pkgsMusl.clangStdenv.mkDerivation {
          name = "zallet-db-dump";
          dontUnpack = true;
          dontConfigure = true;
          dontInstall = true;
          buildPhase = ''
            CC="${clangCC}/bin/cc" sh ${./build.sh} ${./bdb.tar.gz}
            gzip -nc "$out/libexec/zallet/db_dump" > "$out/pre.gz"
          '';
        };
"""


def build(ctx):
    target = "path:" + str(ctx) + "#db_dump"
    return Path(run("nix", "build", target, "--no-update-lock-file", "--print-build-logs",
                    "--no-link", "--print-out-paths", capture=True))


def standalone(ctx):
    prepare(ctx)
    out = build(ctx)
    note("Nix output after fixup: " + str(out))
    return out


def warm(ctx, out):
    binary = "libexec/zallet/db_dump"
    digest = sha256((out / binary).read_bytes())
    require(sha256((build(ctx) / binary).read_bytes()) == digest, "Warm helper differs")
    note("Warm lookup returned identical helper bytes")


def unpack(out, dest):
    with gzip.open(out / "pre.gz") as snapshot:
        dest.write_bytes(snapshot.read())
    dest.chmod(0o755)
    return dest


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


def backend(dest):
    f = SRC / "flake.nix"
    f.write_text(nix_recipe(f.read_text()))
    run("nix", "build", ".#zallet-zebra", "--no-update-lock-file", "--print-build-logs",
        cwd=SRC)
    with tarfile.open(SRC / "result/probe.tar.gz") as archive:
        archive.extractall(dest, filter="data")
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
    binary = base / "db_dump"
    require(binary.is_file(), "No helper at the active output path")
    require(os.access(binary, os.X_OK), "NON_EXECUTABLE: helper has no execute permission")
    marker = base / "dbdump-cc.txt"
    require(marker.is_file(), "INCONCLUSIVE: BDB compiler wrapper was not observed")
    note("BDB compiler invoked: " + marker.read_text().strip())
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
    digest = sha256(out)
    match = len(out) == 4638395 and digest == REFERENCE
    note(f"{label} exit={code} stdout_bytes={len(out)} stderr_bytes={len(err)} "
         f"stdout_sha256={digest} headers={headers} ends={ends} framed={framed} "
         f"rows={len(rows)} pairs={pairs} odd_tail={odd} malformed={malformed} "
         f"reference_match={match}")
    require(code == 0 and framed and pairs == 3467 and not odd and not malformed and match,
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
    if label in HISTORICAL:
        note(f"{label} historical binary " + ("MATCH" if digest == HISTORICAL[label] else "DRIFT"))
    if label == "w5-post":
        require(mode == 0o555, "Unexpected Nix executable mode")
    inspect_elf(binary)
    ctx.mkdir()
    shutil.copyfile(binary, ctx / "db_dump")
    (ctx / "db_dump").chmod(0o755)
    shutil.copyfile(FIXTURE, ctx / "wallet.dat")
    (ctx / "wallet.dat").chmod(0o444)
    exercise(label + " host", [ctx / "db_dump"], ctx / "wallet.dat", ctx)
    attempt(label + " scratch build", scratch, label, ctx)


def compare(root):
    note(f"W4 reference stdout_bytes=4638395 sha256={REFERENCE} pairs=3467")
    ctx = root / "inputs"
    out = attempt("w5 standalone build", standalone, ctx)
    if out:
        attempt("warm lookup", warm, ctx, out)
        pre = attempt("w5-pre snapshot", unpack, out, root / "pre")
        if pre:
            attempt("w5-pre", helper, "w5-pre", pre, root / "w5-pre")
        attempt("w5-post", helper, "w5-post", out / "libexec/zallet/db_dump", root / "w5-post")
    # Only now instrument the pinned checkout for the W3 backend build.
    active = attempt("w3 backend capture", backend, root / "evidence")
    if active:
        attempt("w3-backend", helper, "w3-backend", active, root / "w3-backend")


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
        phase = "comparison"
        with tempfile.TemporaryDirectory() as d:
            compare(Path(d))
        require(not FAILURES, "Failed checks: " + ", ".join(FAILURES))
        note("PASS: 3 helpers, 2 environments, 2 exact dumps each")
    except Exception as exc:
        note("STOP at " + phase + ": " + str(exc)[:400])
        raise
    finally:
        if "GITHUB_STEP_SUMMARY" in os.environ:
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fp:
                fp.write("### " + ARCH + "\n\n```text\n" + "\n".join(STEPS) + "\n```\n")


if __name__ == "__main__":
    main()

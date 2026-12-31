"""Exercise the unsigned release arm64 Debian leg on an amd64 host."""
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import tomllib

import probe
import release_probe
import verify_dist as dist

SRC = probe.SRC
ROOT = SRC / "build/runtime-artifact"
ARM = ROOT / "linux-arm64"
INVENTORY = Path("usr/local/share/zallet/debian-copyright")
TARGET = "aarch64-unknown-linux-musl"
WORKFLOW = "binaries-and-deb-release.yml"
STEPS = [
    "Stage exported binaries",
    "Seed cargo target tree with the imported artifacts",
    "Build package (cargo deb --no-build)",
    "Rename package to not collide across the matrix",
    "Smoke test Debian package",
]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def info(message):
    print(message, flush=True)
    if "GITHUB_STEP_SUMMARY" in os.environ:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            print("- " + message, file=f)


def output(*args):
    return subprocess.check_output(args, cwd=SRC, text=True).strip()


def scripts():
    steps = release_probe._scripts(SRC, WORKFLOW, "binaries_deb_release", dist.PINS["common"][WORKFLOW])
    for name in STEPS:
        body = steps[name]
        for key, value in (("platform_key", "linux-arm64"), ("platform", "linux/arm64"),
                           ("target", TARGET), ("arch", "arm64")):
            body = body.replace("${{ matrix." + key + " }}", value)
        probe.check("${{" not in body, "Unresolved expression")
        yield name, body


def arm_elf(path):
    machine = output("readelf", "-hldW", path)
    probe.check("AArch64" in machine and "ELF64" in machine and "INTERP" not in machine
                and "(NEEDED)" not in machine, "Expected static arm64 ELF for " + str(path))


def inspect_deb(deb):
    for field, expected in (("Package", "zallet"), ("Architecture", "arm64"), ("Depends", "")):
        probe.check(output("dpkg-deb", "-f", deb, field) == expected, "Bad " + field)
    combined = dist.copyright(SRC, "arm64")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        subprocess.run(["dpkg-deb", "-x", deb, root], check=True)
        docs = root / "usr" / dist.DOCS
        dist.directory(docs, "arm64")
        dist.source_archive(docs)
        probe.check((root / dist.COPYRIGHT).read_bytes() == combined, "Wrong installed notices")
        for name in ("usr/bin/zallet", "usr/bin/zallet-zebra", "usr/" + dist.HELPER):
            binary = root / name
            probe.check(not binary.is_symlink() and binary.stat().st_mode & 0o111 == 0o111,
                        "Bad executable " + name)
            arm_elf(binary)
        # cargo-deb can strip binaries. Check packaged bytes separately from Nix input.
        helper = sha(root / "usr" / dist.HELPER)
        dist.stream(["dpkg-deb", "--fsys-tarfile", deb], "usr/", "arm64", helper, combined)
        info(f"One merged copyright entry, {len(combined)} bytes, sha256={dist.digest(combined)}")
        info(f"Verified {len(dist.pins('arm64'))} files and 728 source files. Packaged helper sha256={helper}")
    return helper


def main():
    probe.check(probe.ARCH == "amd64" and output("dpkg", "--print-architecture") == "amd64",
                "Wrong packaging architecture")
    probe.prepare()
    info("Zallet tree " + probe.TREE + " on " + probe.git(SRC, "rev-parse", "HEAD"))
    info("Host amd64, target " + TARGET + ", cargo-deb 2.10.0")
    # The inputs were decrypted outside the checkout. Begin with a clean target directory.
    probe.check(not (SRC / "build").exists() and not (SRC / "target").exists(), "Stale build")
    (SRC / "build").mkdir()
    (probe.ROOT / "incoming").rename(ROOT)
    inventory = ROOT / "linux-amd64" / INVENTORY
    probe.check(inventory.is_file() and not (ARM / INVENTORY).exists(), "Expected StageX fallback")
    info("StageX inventory sha256=" + sha(inventory))
    for path in [ARM / "zallet", ARM / "zallet-zebra", ARM / "usr/local" / dist.HELPER]:
        probe.check(path.stat().st_mode & 0o777 == 0o644, "Unexpected input mode")
        arm_elf(path)
    native = ARM / "usr/local" / dist.HELPER
    probe.verify(native, dist.W16["arm64"])
    info("Nix input helper sha256=" + sha(native))
    dist.directory(ARM / "usr/local" / dist.DOCS, "arm64")
    version = "v" + tomllib.loads((SRC / "zallet/Cargo.toml").read_text())["package"]["version"]
    env = dict(os.environ, RELEASE_VERSION=version, SMOKE_TEST_DISTRO="bookworm")
    deb = SRC / f"zallet_{version}_arm64.deb"
    for name, body in scripts():
        print("Release step:", name, flush=True)
        subprocess.run(["bash", "-euo", "pipefail"], input=body, text=True, cwd=SRC, env=env, check=True)
        if name == STEPS[1]:
            dist.copyright(SRC, "arm64")
        if name == STEPS[2]:
            for tool in ("strip", "objcopy"):
                info(output("aarch64-linux-gnu-" + tool, "--version").splitlines()[0])
        if name == STEPS[3]:
            helper = inspect_deb(deb)
            info("Unsigned arm64 .deb sha256=" + sha(deb))
    # Repeat with a strict offline install and compare the actual dump without printing wallet bytes.
    command = """set -euo pipefail
test "$(dpkg --print-architecture)" = arm64
dpkg -i /release/package.deb >/dev/null
test "$(dpkg-query -W -f='${Status}' zallet)" = 'install ok installed'
cmp /release/debian-copyright /usr/share/doc/zallet/copyright
(cd /usr/share/doc/zallet/db_dump && sha256sum -c SHA256SUMS >/dev/null)
printf '%s  %s\\n' "$1" /usr/libexec/zallet/db_dump | sha256sum -c -
/usr/libexec/zallet/db_dump -V | grep -F 'Berkeley DB 6.2.23:'
/usr/libexec/zallet/db_dump /fixture.dat | sha256sum
"""
    run = ["docker", "run", "--rm", "--network=none", "--platform", "linux/arm64",
           "-v", f"{SRC}/smoke:/release:ro", "-v", f"{probe.WALLET}:/fixture.dat:ro",
           "debian:bookworm-slim", "bash", "-c", command, "verify", helper]
    result = output(*run)
    probe.check(result.splitlines()[-1] == probe.REFERENCE + "  -", "Wrong QEMU dump")
    info("PASS arm64 Debian on amd64, QEMU install, launcher, Berkeley DB 6.2.23 and reference dump "
         + probe.REFERENCE)


if __name__ == "__main__":
    main()

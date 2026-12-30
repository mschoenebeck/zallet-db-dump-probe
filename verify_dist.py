"""Read the produced archives and final filesystems independently of extraction."""
from collections import Counter
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile
import tempfile

PINS = json.loads(Path(__file__).with_name("expected.json").read_bytes())
DOCS = "share/doc/zallet/db_dump"
COPYRIGHT = "usr/share/doc/zallet/copyright"
HELPER = "libexec/zallet/db_dump"
W16 = {
    "amd64": "7610d44b43318f361cbb7f903f86dd31a4f0cdf3a4024fe2f591250ad86a0c24",
    "arm64": "869462b20c58ba1e1425ef22b6c94e07a4a9eac7dfb1bb505879096d06ce693c",
}


def require(ok, what):
    if not ok:
        raise ValueError(what)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def pins(arch):
    return {**PINS["common"], **PINS[arch]}


def directory(root, arch):
    expected = pins(arch)
    require({p.name for p in root.iterdir()} == expected.keys(), f"File set in {root}")
    for name, sha in expected.items():
        path = root / name
        mode = path.stat().st_mode
        require(path.is_file() and not path.is_symlink() and mode & 4 and not mode & 0o7113
                and digest(path.read_bytes()) == sha, "Bad material " + name)


def source_archive(docs):
    # The independent content pin also covers the headers and trailing padding.
    source = docs / "db-6.2.23-db_dump.tar"
    require(digest(source.read_bytes()) == PINS["common"][source.name], "Unexpected source archive")
    with tarfile.open(source, "r:") as tf:
        files = [m.name for m in tf if m.isfile()]
    require(len(files) == len(set(files)) == 728, "Unexpected source file set")
    require("db-6.2.23/src/crypto/mersenne/mt19937db.c" not in files, "Excluded source restored")
    require(b"mt19937db.c" not in (docs / "NOTICES").read_bytes(), "Stale source notice")


def copyright(src, arch):
    base = src / "build/runtime-artifact/linux-amd64/usr/local/share/zallet/debian-copyright"
    rust = base.read_bytes()
    require(rust.startswith(b"Format: ") and b"target/release/deps/" in rust
            and rust.endswith(b"\n"), "Bad Rust inventory")
    combined = (src / "target/debian-copyright").read_bytes()
    combined.decode("utf-8")
    suffix = combined[len(rust):]
    require(combined.startswith(rust) and digest(suffix) == PINS["copyright_tail"][arch],
            "Lost Rust inventory or changed db_dump copyright")
    return combined


def members(tf, prefix, arch, expected_helper, copy=None):
    folder = prefix + DOCS + "/"
    wanted = {folder + file: sha for file, sha in pins(arch).items()}
    executable = prefix + HELPER
    wanted[executable] = expected_helper
    if copy is not None:
        wanted[COPYRIGHT] = digest(copy)
    seen = Counter()
    for m in tf:
        path = PurePosixPath(m.name)
        require(not path.is_absolute() and ".." not in path.parts, "Unexpected archive path")
        require(path.name not in ("db-6.2.23-stripped.tar.gz", "mt19937db.c"),
                "Unexpected build-only input " + m.name)
        key = path.as_posix()
        if key not in wanted:
            require(not key.startswith(folder), "Extra doc file " + key)
            continue
        seen[key] += 1
        require(m.isfile() and seen[key] == 1, "Non-file or duplicate " + key)
        require(m.mode & 4 and not m.mode & 0o7002, "Unsafe or unreadable " + key)
        require((m.mode & 0o111) == (0o111 if key == executable else 0), "Wrong mode " + key)
        require(digest(tf.extractfile(m).read()) == wanted[key], "Bad member " + key)
    require(seen.keys() == wanted.keys(), "Missing " + str(wanted.keys() - seen.keys()))


def stream(args, *checks):
    with subprocess.Popen(args, stdout=subprocess.PIPE) as proc:
        with proc.stdout, tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
            members(tf, *checks)
            while proc.stdout.read(1024 * 1024):
                pass
        require(proc.wait() == 0, "Could not read filesystem archive")


@contextmanager
def container(image):
    cid = subprocess.check_output(["docker", "create", "--network=none", "--entrypoint",
                                   "/bin/true", image], text=True).strip()
    try:
        yield cid
    finally:
        subprocess.run(["docker", "rm", cid], check=True, stdout=subprocess.DEVNULL)


def image(image_tag, arch, helper, copy=None):
    prefix = "usr/local/" if copy is None else "usr/"
    with container(image_tag) as cid:
        stream(["docker", "export", cid], prefix, arch, helper, copy)
    if copy is None:
        # Scratch has no shell. Mount a static, read-only reader and run as
        # the image's default user, without adding a layer to the image.
        with tempfile.TemporaryDirectory() as tmp:
            reader = Path(tmp) / "reader"
            subprocess.run(["cc", "-static", "-o", reader, "-x", "c", "-"], check=True,
                           input=b"""#include <stdio.h>
int main(int n, char **v) {
    for (int i = 1; i < n; i++) {
        FILE *f = fopen(v[i], "rb");
        if (!f || fgetc(f) == EOF || fclose(f)) return 1;
    }
    return 0;
}
""")
            reader.chmod(0o755)
            subprocess.run(["docker", "run", "--rm", "--read-only", "--network=none",
                            "-v", f"{reader}:/reader:ro", "--entrypoint", "/reader", image_tag,
                            *["/" + prefix + DOCS + "/" + n for n in pins(arch)]], check=True)


def rebuild(docs, work, wallet, reference):
    dest = work / "rebuild"
    with (work / "rebuild.log").open("wb") as output:
        subprocess.run(["sh", "rebuild.sh", dest], check=True, cwd=docs,
                       stdout=output, stderr=subprocess.STDOUT, timeout=600)
    result = subprocess.run([dest / "db-6.2.23/build_unix/db_dump", wallet],
                            capture_output=True, timeout=90, check=True)
    require(not result.stderr and len(result.stdout) == 4638395 and digest(result.stdout) == reference,
            "Rebuilt helper dump differs")


def stagex_version(src, note):
    base = re.search(r"^FROM (stagex/pallet-rust:\S+) AS pallet-rust$",
                     (src / "Dockerfile.stagex").read_text(), re.M)[1]
    result = subprocess.run(["docker", "run", "--rm", "--network=none", "--read-only",
                             "--entrypoint", "/lib/ld-musl-x86_64.so.1", base],
                            capture_output=True, timeout=180)
    version = re.search(rb"musl libc[^\n]*\nVersion ([0-9.]+)", result.stdout + result.stderr)
    note("StageX loader version " + (version[1].decode() if version else "unknown"))
    require(version and version[1] == b"1.2.6", "Review StageX musl notice against actual pallet")


def inspect(src, work, arch, portable, deb, scratch, installed, wallet, reference, note):
    docs = portable / DOCS
    directory(docs, arch)
    source_archive(docs)
    note("W20 verified reduced archive, 728 files, no mt19937db.c or orphaned notice")
    export = src / "build/runtime-artifact" / ("linux-" + arch) / "usr/local"
    directory(export / DOCS, arch)
    if arch == "arm64":
        # Inspect the native backend behind the symlink join and the joined package.
        backend = (src / "result" / HELPER).resolve(strict=True).parents[2]
        directory(backend / DOCS, arch)
        for file, sha in pins(arch).items():
            require(digest((src / "result" / DOCS / file).read_bytes()) == sha, "Nix join " + file)
    sha = digest((export / HELPER).read_bytes())
    note(f"W20 exported helper sha256={sha} W16 match={sha == W16[arch]}")
    require(digest((portable / HELPER).read_bytes()) == sha, "Helper changed in tar")
    with tarfile.open(src / "standalone" / (portable.name + ".tar.gz")) as tf:
        members(tf, portable.name + "/", arch, sha)
    note(f"W20 tar verified {len(pins(arch))} files against independent pins")
    copy = copyright(src, arch)
    unpack = work / "unpack-deb"
    subprocess.run(["dpkg-deb", "-x", deb, unpack], check=True)
    directory(unpack / "usr" / DOCS, arch)
    require((unpack / COPYRIGHT).read_bytes() == copy, "Extracted copyright differs")
    # cargo-deb may strip the ELF. Compare installed and extracted bytes, then
    # independently exercise its output via the fixture migration.
    deb_sha = digest((unpack / "usr" / HELPER).read_bytes())
    stream(["dpkg-deb", "--fsys-tarfile", deb], "usr/", arch, deb_sha, copy)
    image(installed, arch, deb_sha, copy)
    note(f"W20 one copyright entry, {len(copy)} bytes match input, extraction and dpkg install")
    image(scratch, arch, sha)
    note("W20 scratch contents and UID 1000 read passed")
    rebuild(docs, work, wallet, reference)
    note("W20 rebuilt from delivered source, exact reference dump passed")
    if arch == "amd64":
        stagex_version(src, note)
    require(sha == W16[arch], "W16 helper differs, review link inputs before relying on notices")
    note("W20 distribution checks passed")

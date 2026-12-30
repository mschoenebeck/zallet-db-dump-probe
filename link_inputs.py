"""One-shot diagnostics for the pinned public db_dump fixture. No artifact upload."""

import hashlib
from pathlib import Path
import re
import tarfile


# Insert immediately before the existing compiler invocation. Keep the existing
# target, static linkage and linker. Do not capture configure's test links.
TRACE = """take=no
output=
for arg in "$@"; do
    if [ "$take" = yes ]; then
        output=$arg
        take=no
    elif [ "$arg" = -o ]; then
        take=yes
    fi
done
case "$output" in
    db_dump|*/db_dump) set -- "$@" "-Wl,-Map,$PWD/w16.map" ;;
esac
"""

# This file travels only through the local export tree. Hash inputs inside
# the builder while the toolchain is still available. No commands are read
# from the map and no archive contents or environment variables are logged.
COLLECT = r"""
w16="$1/db-6.2.23/build_unix"
test -s "$w16/w16.map" || fail "missing W16 link map"
test -f "$w16/db_dump" || fail "missing W16 link output"
sha256sum "$w16/db_dump" "$dump" > "$w16/w16.outputs"
awk 'NR == 1 { d = $1 } NR == 2 && $1 != d { exit 1 } END { if (NR != 2) exit 1 }' \
    "$w16/w16.outputs" || fail "different ZeWIF helper"
install -d "$prefix/share/zallet"
awk '{
    for (i = 1; i <= NF; ++i) {
        p = $i
        if (p !~ /^\//) continue
        sub(/[:(].*/, "", p)
        if (p ~ /\.(a|o)$/ && !seen[p]++) print p
    }
}' "$w16/w16.map" > "$w16/w16.paths"
test -s "$w16/w16.paths" || fail "no absolute linker input paths"
while IFS= read -r input; do
    test -f "$input" || fail "link input unavailable"
    sha256sum "$input"
done < "$w16/w16.paths" > "$w16/w16.hashes"
sha256sum "$dump" | awk '{print $1}' > "$w16/w16.helper"
tar -czf "$prefix/share/zallet/w16-inputs.tar.gz" -C "$w16" w16.map w16.hashes w16.helper
"""


def instrument(src: Path, arch: str):
    # Called only after prepare() has checked the complete W14 tree.
    if arch == "amd64":
        path = src / "Dockerfile.stagex"
        marker = 'exec clang -target "$TARGET_ARCH" -static -fuse-ld=lld "$@"'
        insert = TRACE
    elif arch == "arm64":
        path = src / "flake.nix"
        marker = '          exec ${clangCC}/bin/cc -static "$@"'
        insert = "".join("          " + line for line in TRACE.splitlines(keepends=True))
    else:
        raise RuntimeError("unsupported architecture")
    text = path.read_text()
    if text.count(marker) != 1 or "w16.map" in text:
        raise RuntimeError("unexpected compiler wrapper")
    path.write_text(text.replace(marker, insert + marker))
    with (src / "tools/db-dump/install.sh").open("a") as f:
        f.write(COLLECT)


def summarize(share: Path, helper: Path, arch: str, note):
    evidence = share / "w16-inputs.tar.gz"
    if evidence.is_symlink() or not evidence.is_file():
        raise RuntimeError("missing W16 export")
    with tarfile.open(evidence, "r:gz") as tf:
        names = ["w16.map", "w16.hashes", "w16.helper"]
        if sorted(tf.getnames()) != sorted(names) or any(
            not m.isfile() or m.size > 32 * 1024 * 1024 for m in tf
        ):
            raise RuntimeError("unexpected W16 export")
        link, records, pre = [tf.extractfile(n).read() for n in names]
    report(link, records, pre, helper, arch, note)


def report(link, records, pre, helper, arch, note):
    if not re.fullmatch(rb"[0-9a-f]{64}\n", pre):
        raise RuntimeError("bad helper fingerprint")
    if helper.is_symlink() or not helper.is_file():
        raise RuntimeError("bad portable helper")
    # A named library can be searched without contributing any object.
    # Both GNU ld and ELF lld render archive members as name.a(member).
    text = link.decode()
    members = {}
    for archive, obj in re.findall(r"([^\s()]+\.a)\(([^()\s]+)\)", text):
        members.setdefault(archive, set()).add(obj)
    bdb = [p for p in members if Path(p).name in ("libdb.a", "libdb-6.2.a")]
    if len(bdb) != 1 or "db_dump.o" not in text or "bt_open.o" not in members[bdb[0]]:
        raise RuntimeError("map does not identify the expected Berkeley DB link")
    hashes = {}
    for record in records.decode().splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  (/[A-Za-z0-9/_.+@=-]+\.(?:a|o))", record)
        if not match or match[2] in hashes or match[2] not in text:
            raise RuntimeError("bad input fingerprint record")
        hashes[match[2]] = match[1]
    external = set(members) - set(bdb)
    if not external or not external <= set(hashes):
        raise RuntimeError("unidentified runtime archive")
    if not any(Path(p).name == "libc.a" for p in external):
        raise RuntimeError("no libc members found")
    if not any(Path(p).name in ("crt1.o", "rcrt1.o", "Scrt1.o") for p in hashes):
        raise RuntimeError("missing static startup object")
    if arch == "arm64" and not any("musl-" in p for p in external):
        raise RuntimeError("no musl store path found")
    portable = hashlib.sha256(helper.read_bytes()).hexdigest()
    if arch == "amd64" and pre.decode().strip() != portable:
        raise RuntimeError("StageX helper differs from portable copy")
    note("W16 map-sha256=" + hashlib.sha256(link).hexdigest())
    note("W16 before-fixups=" + pre.decode().strip())
    note("W16 portable=" + portable)
    note(f"W16 Berkeley DB archive members={len(members[bdb[0]])}")
    for path, digest in sorted(hashes.items()):
        label = "object" if path.endswith(".o") else f"members={len(members.get(path, ()))}"
        note(f"W16 {label} {digest} {path}")
    note("W16 end of linker input inventory")

"""Exercise the pinned release packaging steps locally on one native Linux runner."""

import hashlib
import os
from pathlib import Path
import subprocess
import tomllib

import yaml


def _scripts(src, workflow, job, digest):
    # Check the reviewed bytes before taking any shell fragments from the workflow.
    raw = (src / ".github/workflows" / workflow).read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise RuntimeError("Unexpected workflow contents in " + workflow)
    steps = yaml.safe_load(raw)["jobs"][job]["steps"]
    return {s["name"]: s["run"] for s in steps if "run" in s}


def build(root: Path, src: Path, work: Path, arch: str) -> tuple[Path, Path, str]:
    """Return the unpacked tar root, unsigned .deb and a local scratch image tag."""
    target = {"amd64": "x86_64-unknown-linux-musl", "arm64": "aarch64-unknown-linux-musl"}[arch]
    version = "v" + tomllib.loads((src / "zallet/Cargo.toml").read_text())["package"]["version"]
    key = "linux-" + arch
    tag = "zallet-probe:" + arch
    env = dict(os.environ, PLATFORM_KEY=key, BINARY_SUFFIX=key, PRIMARY_PLATFORM="linux/" + arch,
               RELEASE_VERSION=version, STRIP="strip", OBJCOPY="objcopy")
    release = _scripts(src, "binaries-and-deb-release.yml", "binaries_deb_release",
                       "2f828a569c2879fb8a60e9dac8df4f4cb553a35dd4586c4f61e85ed858667e76")

    def run(*args):
        subprocess.run(args, cwd=src, env=env, check=True)

    def shell(step):
        body = (step.replace("${{ matrix.platform_key }}", key)
                .replace("${{ matrix.target }}", target)
                .replace("${{ matrix.arch }}", arch))
        if "${{" in body:
            raise RuntimeError("Unresolved workflow expression")
        subprocess.run(["bash", "-euo", "pipefail"], cwd=src, env=env, check=True,
                       input=body, text=True)

    builder = ["docker", "buildx", "build", "--platform", "linux/" + arch, "--progress=plain"]
    if arch == "amd64":
        stagex = _scripts(src, "build-and-push-docker-hub.yaml", "build-and-push",
                          "5a914a260fe4c3cf9e3d2a11ba502546d0bbe5087e1301710bd6eb622e5e8e7e")
        # The same builder and unchanged context let BuildKit reuse the compilation.
        builder.extend(["--file", "Dockerfile.stagex"])
        run(*builder, "--target", "runtime", "--load", "--tag", tag, ".")
        run(*builder, "--target", "export", "--output", "type=local,dest=./out", ".")
        shell(stagex["Collect runtime artifacts per platform"])
    else:
        arm = _scripts(src, "build-arm64-nix.yml", "build-arm64",
                       "645aaebc96c909d4dd13bc25666b9cfa9f79c131dc4a60605df6d885ecf46a94")
        # Keep temporary paths inside this disposable checkout and freeze the flake.
        (src / "build/tmp").mkdir(parents=True)
        nix = arm["Build static aarch64-musl binaries (reproducible)"]
        shell(nix.replace("nix build .#zallet", "nix build .#zallet --no-update-lock-file")
              .replace("/tmp/", "build/tmp/"))
        shell(arm["Stage the runtime artifact (export layout, linux-arm64)"]
              .replace("/tmp/", "build/tmp/"))
        # Only the context and Dockerfile, ending at the heredoc terminator.
        image = arm["Build + push the arm64 image variant (by digest)"]
        shell(image[image.index("mkdir -p ctx\n"):image.index("\nDF\n") + len("\nDF\n")])
        run(*builder, "--load", "--tag", tag, "ctx")

    # Model the Actions artifact handoff locally. Both images used the original modes.
    download = src / "build/runtime-artifact"
    (src / "build/runtime").rename(download)
    for item in download.rglob("*"):
        if item.is_symlink():
            raise RuntimeError(f"Unexpected artifact symlink {item}")
        if item.is_file():
            item.chmod(0o644)
    if arch == "arm64":
        # Recreate the shared, architecture-independent input without transferring
        # artifacts between jobs. Exercise the release's actual amd64 fallback path.
        copyright_file = download / "linux-amd64/usr/local/share/zallet/debian-copyright"
        copyright_file.parent.mkdir(parents=True)
        run("cargo", "run", "--locked", "-p", "gen-copyright", "--", "--out", copyright_file)

    print(f"Packaging {key} after resetting downloaded files to 0644", flush=True)
    shell(release["Stage exported binaries"])
    shell(release["Prepare standalone release tarball"])
    name = f"zallet-{version}-{key}"
    tarball = src / "standalone" / (name + ".tar.gz")
    run("tar", "-xzf", tarball, "-C", work)

    shell(release["Seed cargo target tree with the imported artifacts"])
    # Native strip and objcopy on both runners. Skip the cross-binutils apt setup.
    package = release["Build package (cargo deb --no-build)"]
    shell(package[package.index("cargo deb --no-build --target "):])
    shell(release["Rename package to not collide across the matrix"])
    deb = src / f"zallet_{version}_{arch}.deb"
    for field, expected in [("Package", "zallet"), ("Architecture", arch), ("Depends", "")]:
        value = subprocess.check_output(["dpkg-deb", "--field", deb, field], text=True).strip()
        if value != expected:
            raise RuntimeError(f"Unexpected Debian {field}={value!r}")
    run("sha256sum", tarball, deb)
    return work / name, deb, tag

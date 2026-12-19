"""Build both PAMR cards from pi-gen's arm64 Lite export without mounting a disk."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
from urllib.parse import urlsplit

from deploy.installer import PACKAGES, PROJECT_ROOT
from deploy.image import FILES, TARGET, UNIT, setup_files
from deploy.image.manifest import write_catalog

PI_GEN = "ac7da68984dee90bee0e581a3dd2af067ec824bd"
LITE_URL = ("https://downloads.raspberrypi.com/raspios_lite_arm64/images/"
            "raspios_lite_arm64-2026-12-18/2026-12-18-raspios-trixie-arm64-lite.img.xz")
LITE_SHA256 = "f825dceb1d0e3429b920a51cd21fb41a20d806e1f4c13290830c320729cc9ccf"
RAW_SHA256 = "369837974cb077ddd5759af4f29c8e476284353cb9f531455d07479e4ba95a74"


def run(*args, **options):
    return subprocess.run(args, check=True, **options)


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(2**20), b""):
            digest.update(block)
    return digest.hexdigest()


def split_image(image, work):
    # Only ordinary image files with the pi-gen DOS partition layout are valid.
    if not image.is_file():
        raise ValueError("Expected a regular pi-gen image file")
    with image.open("rb") as source:
        mbr = source.read(512)
        start, size = struct.unpack_from("<II", mbr, 462 + 8)
        if (mbr[510:] != b"\x55\xaa" or mbr[450] not in (11, 12) or mbr[466] != 131
                or not start or not size or (start + size) * 512 != image.stat().st_size):
            raise ValueError("Expected FAT boot and final ext4 root partitions")
        source.seek(0)
        with (work / "boot").open("wb") as boot:
            remaining = start * 512
            while remaining:
                block = source.read(min(remaining, 2**20))
                if not block:
                    raise ValueError("Truncated boot partition")
                boot.write(block)
                remaining -= len(block)
        with (work / "rootfs").open("wb") as root:
            shutil.copyfileobj(source, root, 2**20)


def read_fs(work, path, name):
    run("debugfs", "-R", f"dump {path} {name}", "rootfs", cwd=work)
    if not (work / name).is_file() or not (work / name).stat().st_size:
        raise ValueError(f"Cannot read {path}")


def offline_packages(work):
    """Resolve only missing arm64 packages, using the base system's signed indexes."""
    read_fs(work, "/var/lib/dpkg/status", "status")
    installed = run("dpkg-query", f"--admindir={work}", "-W",
                    "-f=${Package} ${db:Status-Status}\\n", capture_output=True, text=True)
    present = {line.split()[0] for line in installed.stdout.splitlines() if line.endswith(" installed")}
    missing = [name for name in PACKAGES if name not in present]
    if not missing:
        return []
    for repo in ("debian", "raspberrypi"):
        read_fs(work, f"/usr/share/keyrings/{repo}-archive-keyring.pgp", repo + ".gpg")
    for folder in ("lists/partial", "cache/archives/partial", "empty"):
        (work / folder).mkdir(parents=True)
    (work / "sources.list").write_text(
        f"deb [signed-by={work}/debian.gpg] https://deb.debian.org/debian trixie main\n"
        f"deb [signed-by={work}/raspberrypi.gpg] https://archive.raspberrypi.com/debian trixie main\n")
    # Keep host hooks, sources, package state and caches out of the ARM solve.
    config = work / "apt.conf"
    config.write_text(f'''APT::Architecture "arm64";
APT::Architectures {{ "arm64"; }};
Dir::Etc::sourceparts "{work}/empty";
Dir::Etc::Parts "{work}/empty";
Dir::Etc::main "-";
Dir::Etc::sourcelist "{work}/sources.list";
Dir::State "{work}";
Dir::State::status "{work}/status";
Dir::Cache "{work}/cache";
Dir::Log "{work}";
Acquire::Languages "none";
Acquire::Retries "3";
''')
    env = dict(os.environ, APT_CONFIG=str(config))
    run("apt-get", "update", "--error-on=any", env=env)
    run("apt-get", "-dy", "--no-install-recommends", "--no-remove", "install", *missing, env=env)
    packages = sorted((work / "cache/archives").glob("*.deb"))
    if not packages:
        raise ValueError("Missing offline dependencies")
    (work / "sources.list").write_text("")
    run("apt-get", "-s", "--no-download", "--no-remove", "--no-install-recommends",
        "install", *packages, env=env, stdout=subprocess.DEVNULL)
    return packages


def populate(work, packages):
    payload = work / "payload"
    for name in setup_files(PROJECT_ROOT):
        path = PROJECT_ROOT / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Missing or linked payload file: {name}")
        (payload / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, payload / name)
    for package in packages:
        (payload / "packages").mkdir(exist_ok=True)
        shutil.copyfile(package, payload / "packages" / package.name)
    shutil.copyfile(PROJECT_ROOT / "deploy/image" / UNIT, work / UNIT)
    unit = "/etc/systemd/system/" + UNIT
    commands = [f"mkdir {TARGET}", f"write {UNIT} {unit}", f"set_inode_field {unit} mode 0100644",
                f"symlink /etc/systemd/system/multi-user.target.wants/{UNIT} ../{UNIT}"]
    for path in sorted(payload.rglob("*")):
        name = path.relative_to(payload).as_posix()
        if not re.fullmatch(r"[a-zA-Z0-9_./+~%:-]+", name):
            raise ValueError(f"Unsupported image path: {name}")
        dest = f"{TARGET}/{name}"
        if path.is_dir():
            commands += [f"mkdir {dest}", f"set_inode_field {dest} mode 040755"]
        else:
            commands += [f"write payload/{name} {dest}", f"set_inode_field {dest} mode 0100644"]
    commands += [f"set_inode_field {TARGET} mode 040755"]
    edit(work, commands)
    # Dump individual files without attempting to restore root ownership on
    # the unprivileged build host. Check the unit and its boot link as well.
    checks = [(work / UNIT, unit)]
    checks.extend((path, f"{TARGET}/{path.relative_to(payload).as_posix()}")
                  for path in payload.rglob("*") if path.is_file())
    dump = "".join(f"dump {dest} check-{i}\n" for i, (_, dest) in enumerate(checks))
    run("debugfs", "-f", "-", "rootfs", cwd=work, input=dump, text=True, stdout=subprocess.DEVNULL)
    for i, (source, dest) in enumerate(checks):
        if source.read_bytes() != (work / f"check-{i}").read_bytes():
            raise ValueError(f"Image read-back failed for {dest}")
    link = f"/etc/systemd/system/multi-user.target.wants/{UNIT}"
    stat = run("debugfs", "-R", f"stat {link}", "rootfs", cwd=work, capture_output=True, text=True)
    if f"../{UNIT}" not in stat.stdout:
        raise ValueError("First boot service is not enabled")


def edit(work, commands):
    result = run("debugfs", "-w", "-f", "-", "rootfs", cwd=work,
                 input="\n".join(commands) + "\n", capture_output=True, text=True)
    # debugfs can report command errors while returning zero.
    if any(line and not line.startswith("debugfs ") for line in result.stderr.splitlines()):
        raise ValueError(result.stderr)


def write_menu_helpers(output):
    """Bundle release checksums and icons without any build-machine paths."""
    catalog = json.loads((output / "pamr-imager.json").read_text())
    catalog["icons"] = {}
    for entry in catalog["os_list"]:
        for key in ("icon", "url"):
            entry[key] = Path(urlsplit(entry[key]).path).name
        icon = output / entry["icon"]
        catalog["icons"][icon.name] = icon.read_text(encoding="utf-8")
    payload = base64.b64encode(json.dumps(catalog).encode()).decode("ascii")
    for template, filename in (("windows.cmd", "Create-Windows-Menu.cmd"),
                               ("linux.sh", "Create-Linux-Menu.sh")):
        script = (PROJECT_ROOT / "deploy/image" / template).read_text().replace("__CATALOG__", payload)
        target = output / filename
        if template.endswith(".cmd"):
            script = script.replace("\n", "\r\n")
        target.write_bytes(script.encode("ascii"))
        if template.endswith(".sh"):
            target.chmod(0o755)


def build(output, version, base, from_source=False):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,48}", version):
        raise ValueError("Invalid version")
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pamr-build-") as scratch:
        work = Path(scratch)
        if base is None:
            base = work / "lite.img.xz"
            run("curl", "-fSL", "--retry", "3", "-o", base, LITE_URL)
        if not base.is_file():
            raise ValueError("Expected an image file")
        if not from_source:
            expected = LITE_SHA256 if base.suffix == ".xz" else RAW_SHA256
            if sha256(base) != expected:
                raise ValueError("The Lite image does not match the pinned SHA-256")
        if base.suffix == ".xz":
            with (work / "lite.img").open("wb") as raw:
                run("xz", "-dc", base, stdout=raw)
            base = work / "lite.img"
        split_image(base, work)
        read_fs(work, "/etc/rpi-issue", "issue")
        if PI_GEN not in (work / "issue").read_text():
            raise ValueError("Unexpected pi-gen revision")
        packages = offline_packages(work)
        populate(work, packages)
        shutil.copyfile(PROJECT_ROOT / "docs/IMAGES.md", output / "IMAGES.md")
        for role in ("sender", "receiver"):
            print(f"Building {role}…", flush=True)
            (work / "role").write_text(role + "\n")
            edit(work, ([f"rm {TARGET}/role"] if role == "receiver" else []) +
                 [f"write role {TARGET}/role", f"set_inode_field {TARGET}/role mode 0100644"])
            read_fs(work, TARGET + "/role", role)
            if (work / role).read_text().strip() != role:
                raise ValueError("Role read-back failed")
            run("e2fsck", "-fn", work / "rootfs")
            image = output / f"pamr-{role}-arm64-{version}.img.xz"
            partial = image.with_suffix(".partial")
            with partial.open("wb") as archive:
                with subprocess.Popen(["xz", "-T3", "-2", "-c"], stdin=subprocess.PIPE,
                                      stdout=archive) as compressor:
                    with compressor.stdin as stream:
                        for part in ("boot", "rootfs"):
                            with (work / part).open("rb") as source:
                                shutil.copyfileobj(source, stream, 2**20)
                    if compressor.wait():
                        raise RuntimeError("Compression failed")
            partial.replace(image)
            print(image, flush=True)
        write_catalog(output, version)
        write_menu_helpers(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("dist/pamr"))
    parser.add_argument("--version", default="v1.0.0-rc3")
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--base", type=Path, help="Cached official Lite .img or .img.xz")
    inputs.add_argument("--pi-gen-image", type=Path, help="Trusted locally built stage2 .img")
    args = parser.parse_args()
    build(args.output.resolve(), args.version, args.pi_gen_image or args.base, bool(args.pi_gen_image))

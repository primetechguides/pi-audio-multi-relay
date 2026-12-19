"""Generate Raspberry Pi Imager entries for local files or a hosted repository."""

import argparse
from datetime import date
import hashlib
import json
import lzma
from pathlib import Path, PureWindowsPath
import re
import shutil
from urllib.parse import urlsplit

MODELS = {"5": "pi5-64bit", "4": "pi4-64bit", "3": "pi3-64bit", "Zero 2 W": "pi3-64bit"}
DESCRIPTIONS = {
    "sender": "Capture audio and stream it to receivers in the same group.",
    "receiver": "Play your group’s stream through a local output or Bluetooth speakers.",
}


def measure(stream):
    size = 0
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(2**20), b""):
        size += len(block)
        digest.update(block)
    return size, digest.hexdigest()


def windows_catalog(folder, destination):
    """Rebase local Imager metadata without copying or recompressing images."""
    target = PureWindowsPath(destination)
    if not target.is_absolute():
        raise ValueError("Expected an absolute Windows folder")
    data = json.loads((folder / "pamr-imager.json").read_text())
    for entry in data["os_list"]:
        for field in ("url", "icon"):
            name = Path(urlsplit(entry[field]).path).name
            entry[field] = (target / name).as_uri()
    path = folder / "pamr-imager-windows.json"
    path.write_text(json.dumps(data, indent=2) + "\n")


def write_catalog(folder, version, base_url=None):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,48}", version):
        raise ValueError("Invalid version")
    if base_url is not None:
        url = urlsplit(base_url)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.query or url.fragment):
            raise ValueError("Use the HTTPS directory containing the images")

    def link(path):
        return base_url.rstrip("/") + "/" + path.name if base_url else path.resolve().as_uri()

    entries = []
    sums = []
    devices = [{"name": "Raspberry Pi " + model, "description": "64-bit Raspberry Pi OS Lite",
                "tags": [tag], "architecture": "armv8"} for model, tag in MODELS.items()]
    for role, description in DESCRIPTIONS.items():
        image = folder / f"pamr-{role}-arm64-{version}.img.xz"
        icon = folder / f"pamr-{role}.svg"
        colour = "#d9f477" if role == "sender" else "#93d9dc"
        arrow = "M42 24l8 8-8 8" if role == "sender" else "M50 24l-8 8 8 8"
        icon.write_text(f'''<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">
<rect width="64" height="64" rx="16" fill="{colour}"/>
<path fill="none" stroke="#17201b" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"
 d="M12 28v8 M18 21v22 M24 15v34 M30 21v22 M36 28v8 {arrow}"/></svg>\n''')
        with image.open("rb") as source:
            size, checksum = measure(source)
        with lzma.open(image) as raw:
            raw_size, raw_hash = measure(raw)
        if not raw_size or raw_size % 512:
            raise ValueError("Invalid disk size")
        entries.append({
            "name": "PAMR " + role.title(), "description": description + " " + version,
            "icon": link(icon), "url": link(image), "devices": list(dict.fromkeys(MODELS.values())),
            "release_date": date.today().isoformat(), "init_format": "cloudinit-rpi",
            "capabilities": ["user_required"], "extract_size": raw_size,
            "extract_sha256": raw_hash, "image_download_size": size, "image_download_sha256": checksum,
        })
        sums.append(f"{checksum}  {image.name}\n")
    catalog = json.dumps({"imager": {"devices": devices}, "os_list": entries}, indent=2) + "\n"
    (folder / "pamr-imager.json").write_text(catalog)
    if not base_url:
        (folder / "pamr.rpi-imager-manifest").write_text(catalog)
    (folder / "SHA256SUMS").write_text("".join(sums))
    helper = folder / "manifest.py"
    if helper.resolve() != Path(__file__).resolve():
        shutil.copyfile(__file__, helper)
    print("Repository ready in", folder)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--version")
    parser.add_argument("--base-url", help="HTTPS folder containing the two images and icons")
    parser.add_argument("--windows-folder", help="Rebase an existing menu to a Windows folder")
    args = parser.parse_args()
    if args.windows_folder:
        windows_catalog(args.folder, args.windows_folder)
        parser.exit()
    version = args.version
    if not version:
        names = list(args.folder.glob("pamr-sender-arm64-*.img.xz"))
        if len(names) != 1:
            parser.error("Choose a single pair of images with --version")
        version = names[0].name[len("pamr-sender-arm64-"):-len(".img.xz")]
    write_catalog(args.folder, version, args.base_url)

#!/bin/sh
set -eu
exec python3 - "$0" <<'PY'
import base64
import hashlib
import json
from pathlib import Path
import sys

folder = Path(sys.argv[1]).resolve().parent
catalog = json.loads(base64.b64decode("__CATALOG__"))
icons = catalog.pop("icons")
available = []
for entry in catalog["os_list"]:
    image = folder / entry["url"]
    if not image.is_file():
        continue
    print("Checking", image.name, flush=True)
    digest = hashlib.sha256()
    with image.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    if digest.hexdigest() != entry["image_download_sha256"]:
        sys.exit("Checksum mismatch for " + image.name)
    icon = folder / entry["icon"]
    icon.write_text(icons[icon.name], encoding="utf-8")
    entry.update(url=image.as_uri(), icon=icon.as_uri())
    available.append(entry)
if not available:
    sys.exit("Copy a matching PAMR .img.xz file into this folder first.")
catalog["os_list"] = available
output = folder / "pamr-imager.json"
menu = json.dumps(catalog, indent=2) + "\n"
output.write_text(menu, encoding="utf-8")
(folder / "pamr.rpi-imager-manifest").write_text(menu, encoding="utf-8")
print("Select this file in Imager under Content Repository:", output)
PY

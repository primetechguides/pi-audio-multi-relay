"""Shared payload for Raspberry Pi images and web setup on existing systems."""

UNIT = "pamr-firstboot.service"
TARGET = "/opt/pamr-image"
FILES = [
    "LICENSE", "pi-audio-multi-relay", "deploy/__init__.py", "deploy/installer.py",
    "deploy/pamr-web-control", "deploy/image/__init__.py",
    "deploy/image/firstboot.py",
    *[f"{folder}/{f}" for folder in ("webui", "deploy/image/wizard")
      for f in ("index.html", "style.css", "app.js")],
]


def setup_files(root):
    return FILES + [str(p.relative_to(root)) for p in sorted((root / "pibridge").glob("*.py"))]

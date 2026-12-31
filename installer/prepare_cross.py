"""Fetch pinned CPython and target wheels without executing foreign binaries."""
import argparse
import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "build" / "cross"
# SHA256 values from astral-sh/uv 0.12.7, crates/uv-python/download-metadata.json.
TARGETS = {
    "linux-x64": ("x86_64-unknown-linux-gnu", "232f75c9dd6733b41a8101b5076b2a248360722dedded5688f4ac7d5931d8eac"),
    "mac-arm64": ("aarch64-apple-darwin", "a84adc050a29e0c7387c885ff13e6ac4b0027f9e841359e200d647313dbb5b03"),
    "mac-x64": ("x86_64-apple-darwin", "77bfa2b959edc0d653830f14f08ab8260156d4b5930368886d4e1c6a76f1d2d4"),
}

# npm @embedded-postgres native runtime, pinned to the distribution's SHA-512.
PG_RELEASE = "16.16.0-beta.19"
PG_SHA512 = {
    "linux-x64": "f7dc45c1197efdda245140438d40b8d82294ad653ea3d88995b93853bfd2d112777cddc8da0dc399c8f548180a965ae0bc55cf45ba2a301f92b00a66ebf5bd11",
    "mac-arm64": "f864e3ab62c6050c67a9cbe9b9dbfd465a845591d53734e1516c1cacdcb812c96e7074003bb0d5afa316287976f2ba5ccd96674ac7f4807a883006c910c4ca87",
    "mac-x64": "2d0ac4eed3117e7a032d5472b691b7d44c47e8778e6296deba31ffd9fe93568a61ff77d9747945af025e7e3c4758340d2661e86fcfef464a72feec4f43734a5c",
}


def database_archive(target):
    file = CACHE / target / "postgres.tgz"
    if not file.is_file():
        package = target.replace("mac-", "darwin-")
        url = f"https://registry.npmjs.org/@embedded-postgres/{package}/-/{package}-{PG_RELEASE}.tgz"
        subprocess.run(["curl.exe", "-fsSL", "--retry", "2", "--max-time", "210", "-o", file, url], check=True)
    with file.open("rb") as source:
        if hashlib.file_digest(source, "sha512").hexdigest() != PG_SHA512[target]:
            raise RuntimeError(f"{target} PostgreSQL checksum mismatch")
    return file


def prepare(target):
    arch, digest = TARGETS[target]
    folder = CACHE / target
    folder.mkdir(exist_ok=True, parents=True)
    database_archive(target)
    archive = folder / "python.tar.gz"
    if not archive.exists() or hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
        url = ("https://releases.astral.sh/github/python-build-standalone/releases/download/20260825/"
               f"cpython-3.11.16%2B20260825-{arch}-install_only_stripped.tar.gz")
        subprocess.run(["curl.exe", "-fsSL", "--retry", "2", "--max-time", "200", "-o", archive, url], check=True)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
        raise RuntimeError(f"{target} CPython checksum mismatch")
    print(target, "CPython verified", flush=True)
    linux = target.startswith("linux")
    platform = "x86_64-manylinux_2_35" if linux else arch
    packages = [
        "PySide6-Essentials==6.8.3", "pillow>=10,<12", "openpyxl==3.1.5",
        "numpy==1.26.4", "onnxruntime==1.20.1", "opencv-python-headless==4.10.0.84",
        "pyclipper", "shapely<2.2", "pyyaml", "tqdm", "six", "keyring>=25,<26",
        "cryptography>=43", "psycopg[binary]>=3.2,<3.4",
    ]
    if linux:
        packages += ["python-xlib", "SecretStorage"]
    else:
        packages += ["pyobjc-framework-Quartz>=10,<12", "pyobjc-framework-ApplicationServices>=10,<12",
                     "rubicon-objc"]
    subprocess.run(["uv", "pip", "install", "--python", sys.executable, "--target", folder / "site",
                    "--python-platform", platform, "--python-version", "3.11", "--no-build",
                    "--link-mode", "copy", "--no-progress", "--system-certs", *packages], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("target", choices=TARGETS)
    prepare(parser.parse_args().target)

#!/usr/bin/env python3
"""Download an official Stockfish build into ./engine (no admin rights needed).

Usage:
    python scripts/install_stockfish.py

The binary is placed at ./engine/stockfish (or stockfish.exe on Windows).
The app finds it automatically. Stockfish is a separate GPLv3 project:
https://stockfishchess.org/
"""
from __future__ import annotations

import io
import os
import platform
import shutil
import stat
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE_DIR = ROOT / "engine"
RELEASE = "https://github.com/official-stockfish/Stockfish/releases/latest/download"


def pick_asset() -> tuple[str, str]:
    system = platform.system().lower()
    machine = platform.machine().lower()
    if system == "linux" and machine in ("x86_64", "amd64"):
        return "stockfish-linux-x86-64-universal.tar.gz", "tar"
    if system == "linux" and machine in ("aarch64", "arm64"):
        return "stockfish-linux-arm64-universal.tar.gz", "tar"
    if system == "darwin":
        return "stockfish-macos-universal.tar.gz", "tar"
    if system == "windows" and machine in ("x86_64", "amd64"):
        return "stockfish-windows-x86-64-universal.zip", "zip"
    if system == "windows" and machine in ("aarch64", "arm64"):
        return "stockfish-windows-arm64-universal.zip", "zip"
    raise SystemExit(
        f"No automatic download for {system}/{machine}. Install Stockfish with your "
        "package manager and set STOCKFISH_PATH."
    )


def extract(blob: bytes, kind: str, target: Path) -> Path:
    target.mkdir(parents=True, exist_ok=True)
    wanted = {"stockfish", "stockfish.exe"}
    if kind == "tar":
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:*") as archive:
            for member in archive.getmembers():
                if not member.isfile():
                    continue
                name = Path(member.name).name
                if name in wanted or name.startswith("stockfish-"):
                    out = target / name
                    with archive.extractfile(member) as src, open(out, "wb") as dst:  # type: ignore[union-attr]
                        shutil.copyfileobj(src, dst)
                    os.chmod(out, os.stat(out).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                    return out
    else:
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                name = Path(info.filename).name
                if name.lower() in wanted:
                    out = target / name
                    with archive.open(info) as src, open(out, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    return out
    raise SystemExit("Downloaded archive did not contain a Stockfish binary.")


def main() -> int:
    asset, kind = pick_asset()
    url = f"{RELEASE}/{asset}"
    print(f"Downloading {url} ...")
    try:
        with urllib.request.urlopen(url, timeout=120) as response:
            blob = response.read()
    except Exception as exc:
        raise SystemExit(f"Download failed: {exc}\nInstall Stockfish with your package manager instead.")
    extracted = extract(blob, kind, ENGINE_DIR / "download-tmp")
    final_name = "stockfish.exe" if extracted.name.lower() == "stockfish.exe" else "stockfish"
    final_path = ENGINE_DIR / final_name
    if final_path.exists():
        final_path.unlink()
    shutil.move(str(extracted), str(final_path))
    shutil.rmtree(ENGINE_DIR / "download-tmp", ignore_errors=True)
    print(f"Installed Stockfish at {final_path}")
    print("Restart the server if it is already running.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

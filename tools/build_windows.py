"""Build a portable x64 Windows ZIP. Never install drivers or open COM ports."""

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile


ROOT = Path(__file__).resolve().parents[1]


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def copy_driver(archive, destination):
    """Read one known installer into a fixed path; do not extract arbitrary paths."""
    destination.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as source:
        matches = [item for item in source.infolist()
                   if Path(item.filename).name.casefold() in ("ch340ser.exe", "ch341ser.exe") and not item.is_dir()]
        if len(matches) != 1 or matches[0].file_size > 50_000_000:
            raise ValueError("Expected one CH340SER.EXE or CH341SER.EXE in the driver ZIP")
        installer = destination / Path(matches[0].filename).name
        with installer.open("xb") as stream:
            stream.write(source.read(matches[0]))
    shutil.copyfile(ROOT / "docs" / "CH340_DRIVER_RU.txt", destination / "README.txt")
    return {"archive_sha256": sha256(archive), "installer": installer.name,
            "installer_sha256": sha256(installer), "source": "user-provided archive; not installed or executed"}


def copy_licenses(destination):
    destination.mkdir()
    for package in ("bronkhorst-propar", "pyserial", "pyinstaller"):
        distribution = metadata.distribution(package)
        for file in distribution.files or ():
            if any("license" in part.casefold() or "copying" in part.casefold() for part in file.parts):
                source = distribution.locate_file(file)
                if source.is_file():
                    shutil.copyfile(source, destination / f"{package}-{file.name}")
    base = Path(sys.base_prefix)
    for label, source in (("Python-LICENSE.txt", base / "LICENSE.txt"),
                          ("Tcl-license.terms", base / "tcl" / "tcl8.6" / "license.terms"),
                          ("Tk-license.terms", base / "tcl" / "tk8.6" / "license.terms")):
        if source.is_file():
            shutil.copyfile(source, destination / label)
    # Some wheels (notably pyserial 3.5) do not ship their license as a file.
    for source in (ROOT / "docs" / "licenses").iterdir():
        if source.is_file():
            shutil.copyfile(source, destination / source.name)
    for required in ("bronkhorst-propar-LICENSE", "pyserial-LICENSE.txt", "Python-LICENSE.txt", "Tcl-license.terms", "Tk-license.terms"):
        if not (destination / required).is_file():
            raise RuntimeError(f"Missing bundled license: {required}")


def git_state():
    try:
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True).strip())
        return {"commit": commit, "working_tree_dirty": dirty}
    except (OSError, subprocess.CalledProcessError):
        return {"commit": None, "working_tree_dirty": None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver-zip", type=Path, help="Optional user-supplied CH340 driver archive")
    args = parser.parse_args()
    if sys.platform != "win32" or struct.calcsize("P") != 8 or platform.machine().casefold() not in ("amd64", "x86_64"):
        parser.error("Build on Windows with x64 Python (tested with Python 3.11)")
    if args.driver_zip and not args.driver_zip.is_file():
        parser.error("Driver archive not found")
    sys.path.insert(0, str(ROOT))
    from app_runtime import default_config_text
    import PyInstaller.__main__
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    prefix = "PHIP_Control_win64"
    release = ROOT / "dist" / f"{prefix}_{stamp}"
    release.mkdir(parents=True, exist_ok=False)
    work = ROOT / "build" / f"windows_{stamp}"
    work.mkdir(parents=True, exist_ok=False)
    options = ["--onedir", "--windowed", "--noupx", "--noconfirm", "--name", "PHIPControl",
               "--distpath", str(release), "--workpath", str(work), "--specpath", str(work),
               "--paths", str(ROOT), "--icon", str(ROOT / "assets" / "phip_control.ico"),
               "--hidden-import", "serial.tools.list_ports_windows", "--collect-submodules", "propar",
               "--copy-metadata", "bronkhorst-propar", "--copy-metadata", "pyserial"]
    for name in ("phip_control.ico", "phip_control.png", "valve_cycle.png"):
        options.extend(["--add-data", f"{ROOT / 'assets' / name}{os.pathsep}assets"])
    options.extend(["--add-data", f"{ROOT / 'config.example.json'}{os.pathsep}.", str(ROOT / "launch_phip.py")])
    PyInstaller.__main__.run(options)
    bundle = release / "PHIPControl"
    executable = bundle / "PHIPControl.exe"
    binary = executable.read_bytes()
    pe_offset = struct.unpack_from("<I", binary, 0x3C)[0]
    assert binary[pe_offset:pe_offset + 4] == b"PE\0\0"
    assert struct.unpack_from("<H", binary, pe_offset + 4)[0] == 0x8664, "Not an AMD64 executable"
    (bundle / "config.json").write_text(default_config_text(), encoding="utf-8")
    shutil.copyfile(ROOT / "config.example.json", bundle / "config.example.json")
    shutil.copyfile(ROOT / "docs" / "WINDOWS_PORTABLE_RU.txt", bundle / "START_HERE.txt")
    shutil.copytree(ROOT / "arduino_nmr_ttl", bundle / "arduino_nmr_ttl", ignore=shutil.ignore_patterns("__pycache__"))
    copy_licenses(bundle / "licenses")
    driver = copy_driver(args.driver_zip, bundle / "drivers" / "CH340") if args.driver_zip else None
    packages = {name: metadata.version(name) for name in
                ("bronkhorst-propar", "pyserial", "pyinstaller", "pyinstaller-hooks-contrib")}
    manifest = {"application": "PHIP Control", "built_utc": stamp, "target": "Windows 10/11 x64",
                "build_host": platform.platform(), "python": sys.version, "packages": packages,
                "git": git_state(), "driver": driver, "sources_sha256": {}}
    for name in ("bronkhorst_gui.py", "bronkhorst_ui.py", "app_help.py", "app_identity.py", "app_runtime.py",
                 "cycle_progress.py", "experiment_cycle.py", "experiment_widgets.py", "launch_phip.py",
                 "deployment_check.py", "config.example.json", "tools/build_windows.py",
                 "gas_inventory.py", "gas_inventory_ui.py", "theme.py", "connection_helpers.py", "connection_table.py",
                 "assets/phip_control.ico", "assets/phip_control.png", "assets/valve_cycle.png",
                 "docs/WINDOWS_PORTABLE_RU.txt", "docs/CH340_DRIVER_RU.txt",
                 "docs/licenses/pyserial-LICENSE.txt", "docs/licenses/Tcl-license.terms",
                 "arduino_nmr_ttl/arduino_nmr_ttl.ino"):
        manifest["sources_sha256"][name] = sha256(ROOT / name)
    report = bundle / "offline-self-test.json"
    env = os.environ.copy()
    for key in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"):
        env.pop(key, None)
    env["PATH"] = str(Path(env.get("SystemRoot", r"C:\Windows")) / "System32")
    # Launch from outside both the repository and release, without venv on PATH.
    with tempfile.TemporaryDirectory(prefix="phip-portable-check-") as temporary:
        result = subprocess.run([str(executable), "--self-test", str(report)], cwd=temporary, env=env, timeout=90)
    if result.returncode != 0 or not report.exists() or not json.loads(report.read_text(encoding="utf-8")).get("ok"):
        raise RuntimeError(f"Frozen offline check failed; inspect {report}")
    manifest["exe_sha256"] = sha256(executable)
    manifest["offline_self_test"] = "passed; no COM ports opened"
    (bundle / "build-info.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    archive = Path(shutil.make_archive(str(release), "zip", root_dir=release, base_dir="PHIPControl"))
    archive.with_suffix(".sha256").write_text(f"{sha256(archive)}  {archive.name}\n", encoding="ascii")
    print(f"\nPortable folder: {bundle}\nZIP: {archive}\nOffline self-test: PASS\nDriver was NOT installed.")


if __name__ == "__main__":
    main()

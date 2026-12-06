"""
Finds the RUI3 BSP packages platform.json pins, for tests that resolve the
real boards. Looked for, in order:

  1. the folder named by RUI3_BSP_DIST (as the platform itself reads it),
     holding the release's tarballs, as `tools/bsp.py fetch --out` writes them;
  2. dist/ in the repository, where `tools/bsp.py package` writes them;
  3. the installed PlatformIO package, if it is the pinned version.

Without any of them the tests skip, naming the release and the command that
fetches it. From a tarball only what the tests read is unpacked: every folder,
platform.txt, boards.txt, the .a and .ld files the recipe resolver looks up,
and the prebuilt bootloader images a debug probe writes, into one temporary
folder per test run.
"""

import atexit
import json
import os
import shutil
import sys
import tarfile
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import bsp  # noqa: E402

_unpacked = {}
_workdir = []


def pinned():
    """The pinned release: {"tag", "revision", "release", "repo"}."""
    return bsp.pinned_release(os.path.join(ROOT, "platform.json"))


def family_of_core(core):
    """tools/bsp.py's family name for a board's build.core."""
    for family, info in bsp.MCU_FAMILIES.items():
        if info["core"] == core:
            return family
    raise KeyError("no BSP family has core %r" % core)


def wanted(name):
    """Whether the tests read this file of a BSP package."""
    base = name.rsplit("/", 1)[-1]
    return (name in ("platform.txt", "boards.txt") or base.endswith((".a", ".ld"))
            or (name.startswith("prebuilt/") and base.endswith(".hex")))


def _tarball_dirs():
    dirs = []
    env = os.environ.get("RUI3_BSP_DIST", "").strip()
    if env and "://" not in env:
        dirs.append(os.path.abspath(os.path.expanduser(env)))
    dirs.append(os.path.join(ROOT, "dist"))
    return dirs


def _installed(package, version):
    core = os.environ.get("PLATFORMIO_CORE_DIR") or os.path.join(os.path.expanduser("~"), ".platformio")
    packages = os.path.join(core, "packages")
    if not os.path.isdir(packages):
        return None
    for name in sorted(os.listdir(packages)):
        if name != package and not name.startswith(package + "@"):
            continue
        path = os.path.join(packages, name)
        try:
            with open(os.path.join(path, "package.json")) as f:
                if json.load(f).get("version") == version:
                    return path
        except (OSError, ValueError):
            continue
    return None


def unpack(tarball, dest):
    """Unpack the folders and the files the resolver reads from tarball into dest."""
    with tarfile.open(tarball, "r:gz") as tar:
        for member in tar:
            name = member.name.lstrip("./")
            parts = name.split("/")
            if not name or name.startswith("/") or ".." in parts:
                continue
            path = os.path.join(dest, *parts)
            if member.isdir():
                os.makedirs(path, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if member.isfile() and wanted(name):
                with tar.extractfile(member) as src, open(path, "wb") as out:
                    shutil.copyfileobj(src, out)


def variant_files(family, filename):
    """{variant: text} of every variants/<variant>/<filename> in the pinned BSP
    of family, read from its tarball or the installed package, or
    unittest.SkipTest."""
    pin = pinned()
    asset = bsp.asset_name(family, pin["tag"], pin["revision"])
    for folder in _tarball_dirs():
        tarball = os.path.join(folder, asset)
        if os.path.isfile(tarball):
            found = {}
            with tarfile.open(tarball, "r:gz") as tar:
                for member in tar:
                    parts = member.name.lstrip("./").split("/")
                    if member.isfile() and len(parts) == 3 and parts[0] == "variants" \
                            and parts[2] == filename:
                        with tar.extractfile(member) as f:
                            found[parts[1]] = f.read().decode("utf-8", "replace")
            return found
    package = bsp.MCU_FAMILIES[family]["package"]
    installed = _installed(package, bsp.package_version(pin["tag"], pin["revision"]))
    if installed:
        found = {}
        variants = os.path.join(installed, "variants")
        for variant in sorted(os.listdir(variants)):
            path = os.path.join(variants, variant, filename)
            if os.path.isfile(path):
                with open(path, encoding="utf-8", errors="replace") as f:
                    found[variant] = f.read()
        return found
    raise unittest.SkipTest("the pinned BSP (%s) is not here; fetch it with "
                            "`python tools/bsp.py fetch --pinned --out dist`" % pin["release"])


def pinned_bsp(family):
    """A folder holding the pinned BSP of family, or unittest.SkipTest."""
    if family in _unpacked:
        return _unpacked[family]
    pin = pinned()
    asset = bsp.asset_name(family, pin["tag"], pin["revision"])
    for folder in _tarball_dirs():
        tarball = os.path.join(folder, asset)
        if os.path.isfile(tarball):
            if not _workdir:
                _workdir.append(tempfile.mkdtemp(prefix="rui3-bsp-"))
                atexit.register(shutil.rmtree, _workdir[0], True)
            dest = os.path.join(_workdir[0], family)
            unpack(tarball, dest)
            _unpacked[family] = dest
            return dest
    package = bsp.MCU_FAMILIES[family]["package"]
    installed = _installed(package, bsp.package_version(pin["tag"], pin["revision"]))
    if installed:
        _unpacked[family] = installed
        return installed
    raise unittest.SkipTest(
        "the pinned BSP (%s) is not here: no %s in RUI3_BSP_DIST or dist/, and no installed %s %s. "
        "Fetch it with `python tools/bsp.py fetch --pinned --out dist`."
        % (pin["release"], asset, package, bsp.package_version(pin["tag"], pin["revision"])))

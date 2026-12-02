#!/usr/bin/env python3
"""
Checks of the platform's Windows path limits against Windows itself, for the
windows-paths job of ci.yml.

The platform stops before a framework package would not unpack below
PlatformIO's folders, and before the framework's object files would not fit
below a project's build folder (builder/winpaths.py does the arithmetic).
These commands check that arithmetic on a real Windows: at each limit the
install or build works, and one character past it the platform stops with
its message. They also record what Python and the GNU Arm toolchain do with
paths longer than 259 characters.

Windows reads its long-path setting (LongPathsEnabled) when a process
starts, so the job changes it in one step and checks it in the next ones.

  registry [--expect on|off]
      LongPathsEnabled as the registry holds it, as builder/winpaths.py
      reads it, and as this process got it
  python-probe --long-paths on|off --base FOLDER
      off: Python creates a file of 259 characters but not one of 260, and
      a folder of 247 (one of 248 is only reported); on: a folder and a
      file longer than 259
  core-limit --platform DIR --project-src DIR --base FOLDER
      PlatformIO's core folder one character longer than the packaging
      budget allows stops before the download; at the limit, the nRF52
      package (whose deepest path is that budget) installs and builds
  project-limit --platform DIR --project-src DIR --core DIR --base FOLDER
      a project folder far too long stops and names the build folder's
      limit; one character longer than that stops before compiling; at the
      limit the build works and its longest path is 259 characters
  toolchain-probe --toolchain DIR --base FOLDER
      compile, assemble, archive and link in a folder longer than 259
      characters (with long paths on). It fails only if compiling there
      works: the build stops before such object paths whatever the setting,
      on the grounds that the toolchain cannot open them

Each command appends its results to the job summary. The commands run on
Windows only; the helpers they share are tested on any OS.
"""

import argparse
import os
import re
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "builder"))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import bsp  # noqa: E402
import winpaths  # noqa: E402

# The board the limits are checked with: its package, the nRF52 one, holds a
# path as deep as the packaging budget, so its install reaches MAX_PATH
# exactly at the core folder's limit.
ENVIRONMENT = "rak4631"
PACKAGE = "framework-rui3-nrf52"

SEP = "\\"
CACHE_FOLDER = SEP + ".cache"
PROJECT_BUILD_FOLDER = SEP + ".pio" + SEP + "build"
# Longer than any project folder the build accepts.
FAR_PROJECT = 200
# Folders the probes create in steps, each name at most this long (NTFS takes 255).
SEGMENT = 100

REG_TYPES = {1: "REG_SZ", 2: "REG_EXPAND_SZ", 3: "REG_BINARY", 4: "REG_DWORD", 11: "REG_QWORD"}

PROBE_C = "int probe(void)\n{\n    return 42;\n}\n"
PROBE_S = (".syntax unified\n.thumb\n.global probe_asm\n.type probe_asm, %function\n"
           "probe_asm:\n    bx lr\n")
CPU_FLAGS = ["-mcpu=cortex-m4", "-mthumb"]


def padded(base, length, segment=SEGMENT):
    """base followed by folders named x...x, length characters in all."""
    path = base.rstrip("\\/")
    remaining = length - len(path)
    if remaining < 2:
        raise ValueError("%s leaves no room for a folder within %d characters" % (base, length))
    while remaining:
        name = min(remaining - 1, segment)
        if remaining - 1 - name == 1:
            name -= 1  # leave room for a separator and a name, not a separator alone
        path += SEP + "x" * name
        remaining -= name + 1
    return path


def longest_paths(folder):
    """(longest file path, longest folder path) below folder, in characters."""
    longest_file = longest_folder = 0
    for dirpath, dirnames, filenames in os.walk(folder):
        for name in dirnames:
            longest_folder = max(longest_folder, len(os.path.join(dirpath, name)))
        for name in filenames:
            longest_file = max(longest_file, len(os.path.join(dirpath, name)))
    return longest_file, longest_folder


def install_stop(output, package, cache_limit):
    """Whether output holds the install stop for package, naming cache_limit."""
    return ("%s cannot be installed with PlatformIO's cache folder" % package in output
            and "need it to be at most %d characters" % cache_limit in output)


def build_folder_limit(output):
    """The longest build folder the object-path stop in output allows, or None."""
    match = re.search(r"for this environment it can be at most (\d+)\.", output)
    return int(match.group(1)) if match else None


def summary(lines):
    text = "\n".join(lines) + "\n"
    print(text, flush=True)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text + "\n")


def error(message):
    print("::error::%s" % message, flush=True)


def outcome(done):
    return "works" if done else "fails"


def mark(result, expected):
    """A table cell: the result, and whether it is the expected one."""
    if expected is None:
        return outcome(result)
    return "%s (%s)" % (outcome(result), "as expected" if result == expected else "**unexpected**")


def set_output(name, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("%s=%s\n" % (name, value))


# --- registry ---------------------------------------------------------------

def long_paths_state():
    """(raw value, its type, builder/winpaths.py's reading, this process's state)."""
    import ctypes
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, winpaths.LONG_PATHS_KEY) as key:
            value, kind = winreg.QueryValueEx(key, winpaths.LONG_PATHS_VALUE)
        kind = REG_TYPES.get(kind, "type %d" % kind)
    except OSError:
        value, kind = None, "missing"
    # What Windows decided for this process when it started, from the
    # registry and Python's manifest, which declares long-path support.
    rtl = ctypes.WinDLL("ntdll").RtlAreLongPathsEnabled
    rtl.restype = ctypes.c_ubyte
    return value, kind, winpaths.long_paths_enabled(), bool(rtl())


def cmd_registry(args):
    value, kind, reading, process = long_paths_state()
    on_off = {True: "on", False: "off"}
    summary(["**Long paths:** `LongPathsEnabled` is %s (%s); `builder/winpaths.py` reads it as %s; "
             "this process has them %s." % (value, kind, on_off[reading], on_off[process])])
    if args.expect:
        want = args.expect == "on"
        if reading != want or process != want:
            error("long paths should be %s in a process started after the change" % args.expect)
            return 1
    return 0


# --- python-probe -----------------------------------------------------------

def creates_file(path):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("probe\n")
        with open(path) as f:
            return f.read() == "probe\n"
    except OSError:
        return False


def creates_folder(path):
    try:
        os.makedirs(path)
        return os.path.isdir(path)
    except OSError:
        return False


def file_of(base, length):
    # The file's folder stays well inside the limit for folders, so only the
    # file's own path is at stake.
    folder = padded(base, 200)
    return folder + SEP + "f" * (length - len(folder) - 1)


def cmd_python_probe(args):
    if args.long_paths == "off":
        checks = [
            ("file", 259, True), ("file", 260, False),
            ("folder", 247, True), ("folder", 248, None),
        ]
    else:
        checks = [("file in a folder of 290", 300, True)]
    rows = ["**Python, long paths %s**" % args.long_paths, "",
            "| What | Characters | Result |", "|---|---|---|"]
    failed = False
    for number, (what, length, expected) in enumerate(checks):
        base = os.path.join(args.base, str(number))
        if what == "folder":
            path = padded(base, length)
            done = creates_folder(path)
        elif what == "file":
            path = file_of(base, length)
            done = creates_file(path)
        else:
            folder = padded(base, 290)
            path = folder + SEP + "f" * (length - len(folder) - 1)
            done = creates_file(path)
        assert len(path) == length
        rows.append("| %s | %d | %s |" % (what, length, mark(done, expected)))
        failed |= expected is not None and done != expected
    summary(rows)
    if failed:
        error("Python's limits with long paths %s are not the ones builder/winpaths.py assumes"
              % args.long_paths)
    return 1 if failed else 0


# --- core-limit and project-limit -------------------------------------------

def make_project(folder, platform_dir, src):
    os.makedirs(folder)
    with open(os.path.join(folder, "platformio.ini"), "w") as f:
        f.write("[env:%s]\nplatform = symlink://%s\nboard = %s\nframework = arduino\n"
                % (ENVIRONMENT, platform_dir.replace(SEP, "/"), ENVIRONMENT))
    shutil.copytree(src, os.path.join(folder, "src"))
    return folder


def pio_run(project, core):
    """Build the project's environment with core as PlatformIO's core folder;
    (exit status, output). The output also goes to the log as it comes."""
    command = [sys.executable, "-m", "platformio", "run", "-d", project, "-e", ENVIRONMENT]
    print("::group::%s (core folder %s)" % (project, core), flush=True)
    # From the project folder: python -m puts the current folder first in the
    # import path, and from the platform's folder its platform.py would hide
    # Python's platform module.
    process = subprocess.Popen(command, cwd=project, env=dict(os.environ, PLATFORMIO_CORE_DIR=core),
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               encoding="utf-8", errors="replace")
    lines = []
    for line in process.stdout:
        sys.stdout.write(line)
        lines.append(line)
    status = process.wait()
    print("::endgroup::", flush=True)
    print("exit status %d" % status, flush=True)
    return status, "".join(lines)


def cmd_core_limit(args):
    platform_dir = os.path.abspath(args.platform)
    cache_limit = winpaths.MAX_PATH - winpaths.UNPACK_PREFIX - bsp.PACKAGE_PATH_BUDGET
    core_limit = cache_limit - len(CACHE_FOLDER)
    project = make_project(os.path.join(args.base, "project"), platform_dir, args.project_src)

    over = padded(os.path.join(args.base, "core"), core_limit + 1)
    status, output = pio_run(project, over)
    stopped = (status != 0 and install_stop(output, PACKAGE, cache_limit)
               and not os.path.exists(os.path.join(over, "packages", PACKAGE)))

    at = padded(os.path.join(args.base, "core"), core_limit)
    set_output("core", at)
    status, _ = pio_run(project, at)
    built = status == 0
    # PlatformIO unpacked the package below <core>\.cache\tmp before moving
    # it to <core>\packages, so its deepest file was this long there.
    package_dir = os.path.join(at, "packages", PACKAGE)
    longest_file, _ = longest_paths(package_dir)
    deepest = longest_file - len(package_dir) - 1 if longest_file else 0
    unpacked = len(at + CACHE_FOLDER) + winpaths.UNPACK_PREFIX + deepest

    summary(["**PlatformIO's core folder** (`%s`, packaging budget %d characters)"
             % (ENVIRONMENT, bsp.PACKAGE_PATH_BUDGET), "",
             "| Core folder | Characters | Result |", "|---|---|---|",
             "| one over the limit | %d | %s |" % (
                 len(over), "stops before the download, naming the limit" if stopped
                 else "**does not stop as it should**"),
             "| at the limit | %d | %s |" % (
                 len(at), "installs and builds; the deepest file unpacked at %d characters"
                 % unpacked if built else "**the install or build fails**")])
    if not stopped:
        error("a core folder of %d characters should stop the install of %s" % (len(over), PACKAGE))
    if not built:
        error("a core folder of %d characters should install %s and build" % (len(at), PACKAGE))
    return 0 if stopped and built else 1


def cmd_project_limit(args):
    platform_dir = os.path.abspath(args.platform)
    base = args.base

    far = make_project(padded(base, FAR_PROJECT), platform_dir, args.project_src)
    status, output = pio_run(far, args.core)
    build_limit = build_folder_limit(output)
    if status == 0 or build_limit is None:
        summary(["**Project folder:** one of %d characters did not stop the build." % FAR_PROJECT])
        error("a project folder of %d characters should stop the build" % FAR_PROJECT)
        return 1
    limit = build_limit - len(PROJECT_BUILD_FOLDER)

    over = make_project(padded(base, limit + 1), platform_dir, args.project_src)
    status, output = pio_run(over, args.core)
    stopped = (status != 0 and build_folder_limit(output) == build_limit
               and not os.path.exists(os.path.join(over, ".pio", "build", ENVIRONMENT,
                                                   "FrameworkRUI3")))

    at = make_project(padded(base, limit), platform_dir, args.project_src)
    status, _ = pio_run(at, args.core)
    longest_file, longest_folder = longest_paths(os.path.join(at, ".pio", "build", ENVIRONMENT))
    reach = max(longest_file, longest_folder + winpaths.FOLDER_RESERVE)
    built = status == 0 and reach == winpaths.MAX_PATH

    summary(["**Project folder** (`%s`)" % ENVIRONMENT, "",
             "| Project folder | Characters | Result |", "|---|---|---|",
             "| far too long | %d | stops, naming a build folder of at most %d characters |"
             % (len(far), build_limit),
             "| one over the limit | %d | %s |" % (
                 len(over), "stops before compiling" if stopped else "**does not stop as it should**"),
             "| at the limit | %d | %s |" % (
                 len(at), ("builds" if status == 0 else "**fails to build**")
                 + "; longest file path %d, longest folder %d characters" % (
                     longest_file, longest_folder))])
    if not stopped:
        error("a project folder of %d characters should stop the build before compiling" % len(over))
    if status != 0:
        error("a project folder of %d characters should build" % len(at))
    elif reach != winpaths.MAX_PATH:
        error("at the limit the build's paths should reach %d characters (a file, or a folder "
              "with room for an 8.3 name), not %d" % (winpaths.MAX_PATH, reach))
    return 0 if stopped and built else 1


# --- toolchain-probe --------------------------------------------------------

def run_tool(command):
    """(whether it worked, its first line of output)."""
    try:
        process = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 encoding="utf-8", errors="replace")
    except OSError as exc:  # the toolchain is not where it was said to be
        return False, str(exc)
    lines = process.stdout.strip().splitlines()
    return process.returncode == 0, lines[0] if lines else ""


def toolchain_steps(bin_dir, folder, objects):
    """The probe's steps, writing into folder; archive and link read objects'
    probe.o and probe_asm.o."""
    gcc = os.path.join(bin_dir, "arm-none-eabi-gcc.exe")
    ar = os.path.join(bin_dir, "arm-none-eabi-ar.exe")
    return [
        ("compile", [gcc] + CPU_FLAGS + ["-c", os.path.join(folder, "probe.c"),
                                         "-o", os.path.join(folder, "probe.o")]),
        ("assemble", [gcc] + CPU_FLAGS + ["-c", os.path.join(folder, "probe_asm.S"),
                                          "-o", os.path.join(folder, "probe_asm.o")]),
        ("archive", [ar, "rcs", os.path.join(folder, "libprobe.a"),
                     os.path.join(objects, "probe.o")]),
        ("link", [gcc] + CPU_FLAGS + ["-nostdlib", "-Wl,-e,probe",
                                      os.path.join(objects, "probe.o"),
                                      os.path.join(objects, "probe_asm.o"),
                                      "-o", os.path.join(folder, "probe.elf")]),
    ]


def write_sources(folder):
    os.makedirs(folder)
    for name, text in (("probe.c", PROBE_C), ("probe_asm.S", PROBE_S)):
        with open(os.path.join(folder, name), "w") as f:
            f.write(text)


def cmd_toolchain_probe(args):
    bin_dir = os.path.join(args.toolchain, "bin")
    short = os.path.join(args.base, "short")
    deep = padded(os.path.join(args.base, "long"), 280)
    write_sources(short)
    write_sources(deep)

    results = {}
    for name, command in toolchain_steps(bin_dir, short, short):
        results[name] = [run_tool(command)]
    for name, command in toolchain_steps(bin_dir, deep, short):
        results[name].append(run_tool(command))

    rows = ["**GNU Arm toolchain, long paths on** (`%s`)" % args.toolchain, "",
            "| Step | Short folder | Folder of %d characters | Message |" % len(deep),
            "|---|---|---|---|"]
    for name, ((short_done, _), (deep_done, message)) in results.items():
        rows.append("| %s | %s | %s | %s |" % (name, outcome(short_done), outcome(deep_done),
                                                "" if deep_done else "`%s`" % message.replace("|", "/")))
    summary(rows)

    if not all(result[0][0] for result in results.values()):
        error("the probe's commands should work in a short folder")
        return 1
    if results["compile"][1][0]:
        error("with long paths on, the toolchain compiled into a folder longer than 259 "
              "characters. builder/frameworks/rui3.py stops a build before object paths that "
              "long whatever the setting; that stop could apply with long paths off only.")
        return 1
    return 0


COMMANDS = {
    "registry": cmd_registry,
    "python-probe": cmd_python_probe,
    "core-limit": cmd_core_limit,
    "project-limit": cmd_project_limit,
    "toolchain-probe": cmd_toolchain_probe,
}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check the platform's Windows path limits "
                                                 "against Windows itself.")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("registry", help="report the long-path setting")
    p.add_argument("--expect", choices=("on", "off"), help="fail unless it is this")
    p = sub.add_parser("python-probe", help="what Python creates at and beyond MAX_PATH")
    p.add_argument("--long-paths", choices=("on", "off"), required=True,
                   help="the setting the step runs with")
    p.add_argument("--base", required=True, help="a new folder to create the paths in")
    for name, text in (("core-limit", "PlatformIO's core folder at and over its limit"),
                       ("project-limit", "a project folder at and over its limit")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--platform", required=True, help="the platform's folder")
        p.add_argument("--project-src", required=True, help="a src folder to build")
        p.add_argument("--base", required=True, help="a new folder for the projects and cores")
        if name == "project-limit":
            p.add_argument("--core", required=True, help="PlatformIO's core folder to build with")
    p = sub.add_parser("toolchain-probe", help="the toolchain in a folder beyond MAX_PATH")
    p.add_argument("--toolchain", required=True, help="the toolchain package's folder")
    p.add_argument("--base", required=True, help="a new folder for the probe")
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        parser.error("these checks run on Windows only")
    return COMMANDS[args.command](args)


if __name__ == "__main__":
    sys.exit(main())

"""
Windows path limits for installing the RUI3 framework packages and for
building with them. Pure Python, standard library only.

Windows refuses a path longer than 259 characters (MAX_PATH, 260, counts the
terminating NUL) unless long paths are turned on in the registry, which is
off by default, and the program also declares in its manifest that it copes
with them. A folder must also leave room for an 8.3 file name, so it can be
at most 12 characters shorter than that. Python declares long-path support;
the GNU Arm toolchain the platform uses (ARM's 9-2019-q4-major build) has no
manifest at all, so it never gets long paths.

  - Installing: PlatformIO unpacks a package, in Python, into a temporary
    folder below its cache folder, then moves it to its packages folder.
    With long paths off, each of those folders plus the deepest path in the
    package must fit.
  - Building: the toolchain writes the framework's object files below the
    project's build folder, and those paths must fit whatever the registry
    says.

platform.py loads this file by its path; builder/frameworks/rui3.py imports
it on Windows only.
"""

import os

# The longest path Windows accepts without long paths.
MAX_PATH = 259
# Room CreateDirectory keeps for an 8.3 name (8 + 1 + 3 characters) below a
# new folder, so a folder path can be at most MAX_PATH - 12 characters.
FOLDER_RESERVE = 12

LONG_PATHS_KEY = r"SYSTEM\CurrentControlSet\Control\FileSystem"
LONG_PATHS_VALUE = "LongPathsEnabled"

# PlatformIO unpacks every package into a new tempfile.mkdtemp() folder with
# the prefix "pkg-installing-" (mkdtemp adds 8 random characters) inside
# <cache folder>\tmp (package/manager/_install.py install_from_uri and base.py
# get_tmp_dir in PlatformIO Core 6.1): 29 characters between the cache folder
# and the package's own paths. The package then moves to
# <packages folder>\<package name>\. Both folders are below the core folder
# by default (<core>\.cache and <core>\packages, so unpacking needs 36
# characters below it and the installed package at most 34), but
# PLATFORMIO_CACHE_DIR and PLATFORMIO_PACKAGES_DIR, or the cache_dir and
# packages_dir options, can move each of them anywhere.
UNPACK_PREFIX = len("\\tmp\\pkg-installing-XXXXXXXX\\")
INSTALL_PREFIX = len("\\.cache") + UNPACK_PREFIX

# rui3.py builds the framework's core sources into $BUILD_DIR\FrameworkRUI3
# (one object per source, in the source's own folder below it). For
# framework = arduino, PlatformIO keeps the source's extension in the object
# name and appends .o (radio.c gives radio.c.o), as arduino-cli does.
OBJECT_PREFIX = len("\\FrameworkRUI3\\")
OBJECT_SUFFIX = len(".o")


def _length(folder):
    # A trailing separator would count twice: the arithmetic adds its own.
    return len(folder.rstrip("\\/"))


def long_paths_enabled():
    """Whether Windows has long paths turned on, from the registry value
    HKEY_LOCAL_MACHINE\\SYSTEM\\CurrentControlSet\\Control\\FileSystem\\LongPathsEnabled.

    Returns None where there is no winreg, that is on any system but Windows.
    A missing key or value is Windows' default, off. A value that is not a
    DWORD, or that cannot be read, is taken as off too: the checks then stop
    with advice instead of letting an install fail half-way. Any other DWORD
    than 0 is on.
    """
    try:
        import winreg
    except ImportError:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, LONG_PATHS_KEY) as key:
            value, kind = winreg.QueryValueEx(key, LONG_PATHS_VALUE)
    except OSError:
        return False
    return kind == winreg.REG_DWORD and value != 0


def install_path_overrun(cache_dir, deepest):
    """By how many characters unpacking a package would exceed MAX_PATH.

    cache_dir is PlatformIO's cache folder, deepest the length of the deepest
    path in the package, below its root. Positive means too long with long
    paths off; zero or less fits, and -overrun characters are to spare.
    """
    return _length(cache_dir) + UNPACK_PREFIX + deepest - MAX_PATH


def package_path_overrun(packages_dir, package, deepest):
    """By how many characters the installed package's deepest path,
    <packages_dir>\\<package>\\<path>, would exceed MAX_PATH (as above)."""
    return _length(packages_dir) + len(package) + 2 + deepest - MAX_PATH


def object_path_overrun(build_dir, deepest_source, deepest_folder=0):
    """By how many characters a framework object file's path would exceed
    MAX_PATH, as <build_dir>\\FrameworkRUI3\\<source>.o.

    build_dir is the environment's build folder ($BUILD_DIR, which ends with
    the environment's name), deepest_source the length of the longest core
    source path below the core folder, and deepest_folder that of the longest
    folder holding a source (the object folder must leave room for an 8.3
    name). Positive means too long; zero or less fits.
    """
    base = _length(build_dir) + OBJECT_PREFIX
    return max(base + deepest_source + OBJECT_SUFFIX,
               base + deepest_folder + FOLDER_RESERVE) - MAX_PATH


def source_depths(sources):
    """(longest path, longest folder) of relative source paths, in characters."""
    sources = list(sources)
    if not sources:
        return 0, 0
    return (max(len(s) for s in sources),
            max(len(os.path.dirname(s)) for s in sources))


def install_path_message(package, folder, overrun, kind="cache"):
    """What to tell a user whose PlatformIO folder (kind: "cache" or
    "packages") is too long to install package in."""
    length = _length(folder)
    return (
        "%s cannot be installed with PlatformIO's %s folder\n"
        "  %s\n"
        "which is %d characters long: with Windows long paths turned off, the package's\n"
        "deepest files need it to be at most %d characters. Either:\n"
        "  - turn on long paths: as an administrator, set the DWORD value %s to 1 in\n"
        "    HKEY_LOCAL_MACHINE\\%s\n"
        "    (see https://learn.microsoft.com/windows/win32/fileio/maximum-file-path-limitation),\n"
        "    then open a new terminal or restart the IDE;\n"
        "  - or move PlatformIO's core folder to a short path: set the environment variable\n"
        "    PLATFORMIO_CORE_DIR to a folder such as C:\\pio (and PLATFORMIO_CACHE_DIR or\n"
        "    PLATFORMIO_PACKAGES_DIR too, if they are set), then open a new terminal or\n"
        "    restart the IDE (PlatformIO installs its platforms and packages there again)."
        % (package, kind, folder, length, length - overrun, LONG_PATHS_VALUE, LONG_PATHS_KEY))


def object_path_message(project_build_dir, overrun, project_name):
    """What to tell a user whose build folder is too long for the framework's objects."""
    length = _length(project_build_dir)
    return (
        "the RUI3 framework's object files would need paths of %d characters in this\n"
        "project, and the compiler cannot use paths longer than %d characters, whether\n"
        "Windows long paths are turned on or not. The build folder\n"
        "  %s\n"
        "is %d characters long; for this environment it can be at most %d. Move the\n"
        "project to a shorter folder, or give it a short build folder in platformio.ini,\n"
        "for example:\n"
        "  [platformio]\n"
        "  build_dir = C:\\pio-build\\%s"
        % (MAX_PATH + overrun, MAX_PATH, project_build_dir, length, length - overrun,
           project_name or "my-project"))

import importlib.util
import os
import sys

from platformio.exception import UserSideException
from platformio.public import PlatformBase

# Framework packages are repackaged upstream BSP tags (see tools/bsp.py) that
# platform.json references by release-asset URL. The same file names are also
# looked up, in this order, in:
#   - RUI3_BSP_DIST: a local folder or another base URL (CI uses it to test
#     freshly built tarballs before they are published);
#   - dist/ next to this file, where `tools/bsp.py package` writes them, so a
#     platform installed from a working copy builds without any release.
BSP_DIST_ENV = "RUI3_BSP_DIST"
LOCAL_DIST_DIR = "dist"

CORE_TO_PACKAGE = {
    "STM32WLE": "framework-rui3-stm32wle",
    "nRF5": "framework-rui3-nrf52",
    "apollo3": "framework-rui3-apollo3",
}

IS_WINDOWS = sys.platform == "win32"

# Debug probes, by upload protocol: the PlatformIO package that talks to each
# (installed only when a project chooses that protocol) and, for OpenOCD, the
# interface script and transport.
PROBE_PACKAGES = {"cmsis-dap": "tool-openocd", "stlink": "tool-openocd", "jlink": "tool-jlink"}
OPENOCD_INTERFACES = {
    "cmsis-dap": ["-f", "interface/cmsis-dap.cfg", "-c", "transport select swd"],
    "stlink": ["-f", "interface/stlink.cfg", "-c", "transport select hla_swd"],
}

# The deepest path a framework package may hold, in characters below its root.
# tools/bsp.py refuses to package anything deeper (its PACKAGE_PATH_BUDGET has
# the same value, and a test keeps the two equal), so a core folder that fits
# this budget can unpack every package it makes.
PACKAGE_PATH_BUDGET = 150

# Packages published before tools/bsp.py held them to that budget and that go
# past it, by file name, with the length of their deepest path. The first
# STM32WLE package still holds ST's example projects (STM32CubeWL/Projects),
# 182 characters deep, so a pin, platform_packages entry or RUI3_BSP_DIST that
# selects it is checked against that depth instead.
DEEPER_PACKAGES = {
    "framework-rui3-stm32wle-v4.3.0_400.tar.gz": 182,
}


class WindowsPathLimitError(UserSideException):
    """A framework package would not unpack on Windows; raised before the
    download. PlatformIO prints a UserSideException as its class name and
    message, without a traceback."""


class Rakwirelessrui3Platform(PlatformBase):

    _dist_notice_shown = False

    def is_embedded(self):
        return True

    def configure_default_packages(self, variables, targets):
        board = variables.get("board")
        core = self.board_config(board).get("build.core", "")

        # Reset every BSP package to optional first: in a multi-environment
        # project (rak3172 + rak4631) the same platform instance is configured
        # once per environment, and flags left over from the previous
        # environment would make PlatformIO install BSPs this board never uses.
        for name in CORE_TO_PACKAGE.values():
            if name in self.packages:
                self.packages[name]["optional"] = True
        if core in CORE_TO_PACKAGE:
            self.packages[CORE_TO_PACKAGE[core]]["optional"] = False

        # The probe tools likewise, from this environment's upload protocol.
        # pio debug installs the debug tool's own package by itself.
        for name in set(PROBE_PACKAGES.values()):
            if name in self.packages:
                self.packages[name]["optional"] = True
        protocol = variables.get("upload_protocol",
                                 self.board_config(board).get("upload.protocol", ""))
        if PROBE_PACKAGES.get(protocol) in self.packages:
            self.packages[PROBE_PACKAGES[protocol]]["optional"] = False

        self._apply_bsp_dist_override()
        if IS_WINDOWS and core in CORE_TO_PACKAGE:
            self._check_windows_install_path(CORE_TO_PACKAGE[core])
        return super().configure_default_packages(variables, targets)

    def get_boards(self, id_=None):
        result = super().get_boards(id_)
        if not result:
            return result
        if id_:
            return self._add_debug_tools(result)
        for key in result:
            result[key] = self._add_debug_tools(result[key])
        return result

    def _add_debug_tools(self, board):
        """Debug tools for the probe protocols a board lists.

        pio debug loads the program with the upload target (preload), not
        with gdb's load: the RUI3 bootloader starts an application only with
        the flag an upload sets next to it (see builder/swd.py), and gdb would
        write the program's own sections alone. It stops at the sketch's
        setup(), since main() is the BSP's.
        """
        debug = board.manifest.get("debug", {})
        protocols = board.manifest.get("upload", {}).get("protocols", [])
        tools = debug.setdefault("tools", {})
        default = "cmsis-dap" if "cmsis-dap" in protocols else "jlink"
        for probe in PROBE_PACKAGES:
            if probe not in protocols or probe in tools:
                continue
            if probe == "jlink":
                server = {
                    "package": "tool-jlink",
                    "executable": "JLinkGDBServerCL.exe" if IS_WINDOWS else "JLinkGDBServer",
                    "arguments": ["-singlerun", "-if", "SWD", "-select", "USB",
                                  "-device", debug.get("jlink_device", ""), "-port", "2331"],
                }
            else:
                server = {
                    "package": "tool-openocd",
                    "executable": "bin/openocd",
                    "arguments": (["-s", "$PACKAGE_DIR/openocd/scripts"] + OPENOCD_INTERFACES[probe]
                                  + ["-f", "target/%s.cfg" % debug.get("openocd_target", "")]),
                }
            tools[probe] = {
                "server": server,
                "load_cmds": ["preload"],
                "init_break": "tbreak setup",
                "onboard": False,
                "default": probe == default,
            }
        board.manifest["debug"] = debug
        return board

    def configure_debug_session(self, debug_config):
        if debug_config.speed:
            executable = (debug_config.server or {}).get("executable", "").lower()
            if "openocd" in executable:
                debug_config.server["arguments"].extend(
                    ["-c", "adapter speed %s" % debug_config.speed])
            elif "jlink" in executable:
                debug_config.server["arguments"].extend(["-speed", debug_config.speed])

    def _check_windows_install_path(self, name):
        # PlatformIO unpacks a package below its cache folder and then moves
        # it to its packages folder, and with long paths turned off (the
        # Windows default) Windows refuses any path over 259 characters. Past
        # that the install fails half-way with an error about a file that
        # cannot be found, so stop before the download and say what to change.
        version = self.packages[name].get("version", "")
        if version.startswith("symlink://"):
            return  # linked where it is, never unpacked
        deepest = DEEPER_PACKAGES.get(version.rsplit("/", 1)[-1], PACKAGE_PATH_BUDGET)
        winpaths = _load_winpaths(self.get_dir())
        cache_dir = self.config.get("platformio", "cache_dir")
        packages_dir = self.config.get("platformio", "packages_dir")
        overrun, kind, folder = max(
            (winpaths.install_path_overrun(cache_dir, deepest), "cache", cache_dir),
            (winpaths.package_path_overrun(packages_dir, name, deepest), "packages", packages_dir))
        if overrun <= 0 or winpaths.long_paths_enabled():
            return
        # Only an install unpacks. get_package() looks the spec up among the
        # installed packages exactly as PlatformIO's installer does before it
        # downloads anything; here it runs after _apply_bsp_dist_override(),
        # so it sees the spec that would be installed.
        if self.get_package(name):
            return
        raise WindowsPathLimitError(winpaths.install_path_message(name, folder, overrun, kind))

    def _apply_bsp_dist_override(self):
        env_dist = os.environ.get(BSP_DIST_ENV, "").strip()
        if env_dist and "://" not in env_dist:
            env_dist = os.path.abspath(os.path.expanduser(env_dist))
        local_dist = os.path.join(self.get_dir(), LOCAL_DIST_DIR)

        sources = set()
        for name in CORE_TO_PACKAGE.values():
            options = self.packages.get(name)
            if not options:
                continue
            # A user's platform_packages override has already replaced the
            # version with its own spec; only rewrite release-asset URLs.
            version = options.get("version", "")
            if "/releases/download/" not in version:
                continue
            filename = version.rsplit("/", 1)[-1]
            if env_dist and "://" in env_dist:
                options["version"] = env_dist.rstrip("/") + "/" + filename
                sources.add(env_dist)
            elif env_dist:
                options["version"] = _file_url(os.path.join(env_dist, filename))
                sources.add(env_dist)
            elif os.path.isfile(os.path.join(local_dist, filename)):
                options["version"] = _file_url(os.path.join(local_dist, filename))
                sources.add(local_dist)
        # The platform is loaded by both the pio process and the SCons build
        # process; reporting from the build only gives one line per environment.
        if sources and "SCons" in sys.modules and not Rakwirelessrui3Platform._dist_notice_shown:
            Rakwirelessrui3Platform._dist_notice_shown = True
            print("RUI3: using framework packages from %s" % ", ".join(sorted(sources)))


def _file_url(path):
    return "file://" + path.replace(os.sep, "/")


def _load_winpaths(platform_dir):
    """builder/winpaths.py, loaded by its path.

    Not through sys.path or a "builder" package: one pio process can load the
    platforms of several projects, and each has a builder folder of its own.
    """
    spec = importlib.util.spec_from_file_location(
        "rakwireless_rui3_winpaths", os.path.join(platform_dir, "builder", "winpaths.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

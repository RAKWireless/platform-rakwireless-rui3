"""
Upload and bootloader restore over SWD, through a debug probe.

The RUI3 bootloader decides at reset whether to start the application, and
`at+boot` changes what it decides: before restarting, the running firmware
erases the "start the app" flag (STM32WLE5) or writes a "stay" flag (Apollo3),
and the bootloader then waits for an update until a serial upload finishes. A
probe can be the only way to reach a board that is stuck there, so an upload
over SWD writes the application and also sets the flag the way a finished
serial upload leaves it. It writes nothing else: the bootloader and the
settings at the end of the flash (factory defaults, certificates, user data)
stay as they are.

The bootloader target writes the BSP's prebuilt bootloader and the flag, and
leaves the application and the settings alone.

This module only builds the command lines; the probe tools are PlatformIO's
tool-openocd (CMSIS-DAP and ST-Link probes) and tool-jlink (SEGGER J-Link).
PlatformIO's OpenOCD has no Apollo3 support, so Apollo3 boards take J-Link only.
"""

import os
import sys


class SwdError(Exception):
    pass


IS_WINDOWS = sys.platform == "win32"

# What a probe writes and erases, per family (board manifest build.core).
# Addresses are those of the RUI3 4.x BSPs: the linker scripts put the
# application right after the bootloader, and mcu_basic.h places the flags and
# the settings.
FAMILIES = {
    "STM32WLE": {
        "probes": ("cmsis-dap", "stlink", "jlink"),
        "openocd_target": "stm32wlx",
        "jlink_device": "STM32WLE5CC",
        # The application starts at 0x08006000. The bootloader starts it only
        # when 0x08004000 holds 5a5a5a5a, in a 2 KB page of its own between the
        # bootloader's code (from 0x08000000) and its version block
        # (0x08005000); `at+boot` erases it.
        "app_images": ["prebuilt/stm32wle5xx_bootloader_active_0x08004000.hex"],
        "app_erase": [],
        # The whole 24 KB bootloader area is erased first, as RAK's recovery
        # procedure does, so nothing of a previous bootloader (such as the
        # RUI3 5.x FUOTA one, whose code is laid out differently) is left.
        "bootloader_erase": [(0x08000000, 0x6000)],
        "bootloader_images": ["prebuilt/bootloader_stm32wle5xx.hex",
                              "prebuilt/stm32wle5xx_bootloader_active_0x08004000.hex"],
    },
    "apollo3": {
        "probes": ("jlink",),
        "openocd_target": None,
        "jlink_device": "AMA3B1KK-KBR",
        # The application starts at 0x14000. `at+boot` writes 0xAA at 0xFE000,
        # an 8 KB page that holds only that flag, and the bootloader stays
        # while it is there; erasing the page lets it start the application.
        "app_images": [],
        "app_erase": [(0xFE000, 0x2000)],
        # The RUI3 bootloader sits between Ambiq's secure bootloader (below
        # 0xC000, never touched) and the application.
        "bootloader_erase": [(0xC000, 0x8000), (0xFE000, 0x2000)],
        "bootloader_images": ["prebuilt/bootloader_apollo3_{build.series}.hex"],
    },
}

PROBES = ("cmsis-dap", "stlink", "jlink")
OPENOCD_INTERFACE = {
    "cmsis-dap": ["-f", "interface/cmsis-dap.cfg", "-c", "transport select swd"],
    "stlink": ["-f", "interface/stlink.cfg", "-c", "transport select hla_swd"],
}
JLINK_SPEED = 4000  # kHz


def family(core):
    try:
        return FAMILIES[core]
    except KeyError:
        raise SwdError("this platform cannot use a debug probe with %s boards yet" % core)


def check_probe(core, probe):
    """The probe protocol, if the family supports it; SwdError otherwise."""
    supported = family(core)["probes"]
    if probe not in supported:
        raise SwdError("%s boards take upload_protocol = %s over SWD, not %s%s" % (
            core, " or ".join(supported), probe,
            "; PlatformIO's OpenOCD has no Apollo3 support" if core == "apollo3" else ""))
    return probe


def bsp_files(core, bsp_dir, props):
    """Absolute paths of the BSP files a probe writes, by use, after checking
    that they exist. props expands placeholders such as {build.series}."""
    info = family(core)
    result = {}
    for use in ("app_images", "bootloader_images"):
        paths = []
        for name in info[use]:
            for key, value in props.items():
                name = name.replace("{%s}" % key, value)
            path = os.path.join(bsp_dir, *name.split("/"))
            if not os.path.isfile(path):
                raise SwdError("the BSP has no %s" % path)
            paths.append(path)
        result[use] = paths
    return result


# ---------------------------------------------------------------------------
# Steps: ("erase", address, size) or ("write", path)
# ---------------------------------------------------------------------------

def app_steps(core, app_hex, files):
    info = family(core)
    steps = [("erase", address, size) for address, size in info["app_erase"]]
    steps += [("write", path) for path in [app_hex] + files["app_images"]]
    return steps


def bootloader_steps(core, files):
    info = family(core)
    steps = [("erase", address, size) for address, size in info["bootloader_erase"]]
    steps += [("write", path) for path in files["bootloader_images"]]
    return steps


def describe(core, steps):
    """What the steps erase and write, for the message printed first."""
    lines = []
    for step in steps:
        if step[0] == "erase":
            lines.append("erase 0x%08X-0x%08X" % (step[1], step[1] + step[2] - 1))
        else:
            lines.append("write %s" % os.path.basename(step[1]))
    return lines


# ---------------------------------------------------------------------------
# Command lines
# ---------------------------------------------------------------------------

def _tcl_path(path):
    # OpenOCD reads its -c commands as Tcl: braces keep spaces and backslashes
    # as they are, and forward slashes work on every host.
    return "{%s}" % path.replace("\\", "/")


def openocd_command(openocd_dir, core, probe, steps, extra=()):
    """Argument list for tool-openocd: connect, halt, run the steps, verify
    what was written, then start the board."""
    info = family(core)
    check_probe(core, probe)
    if probe not in OPENOCD_INTERFACE or not info["openocd_target"]:
        raise SwdError("%s is not an OpenOCD probe for %s boards" % (probe, core))
    executable = os.path.join(openocd_dir, "bin", "openocd.exe" if IS_WINDOWS else "openocd")
    args = [executable, "-s", os.path.join(openocd_dir, "openocd", "scripts")]
    args += OPENOCD_INTERFACE[probe]
    args += ["-f", "target/%s.cfg" % info["openocd_target"]]
    args += list(extra)
    commands = ["init", "reset halt"]
    written = []
    for step in steps:
        if step[0] == "erase":
            commands.append("flash erase_address 0x%08X 0x%X" % (step[1], step[2]))
        else:
            commands.append("flash write_image erase %s" % _tcl_path(step[1]))
            written.append(step[1])
    commands += ["verify_image %s" % _tcl_path(path) for path in written]
    commands += ["reset run", "shutdown"]
    for command in commands:
        args += ["-c", command]
    return args


def jlink_script(core, steps):
    """J-Link Commander script for the steps (the device and interface are
    given on the command line)."""
    family(core)
    lines = ["r", "h"]
    for step in steps:
        if step[0] == "erase":
            # The last address of the area, not the first one after it: J-Link
            # erases every sector the range touches, and on STM32WLE5 the
            # first address after the bootloader is the application's.
            lines.append("erase 0x%08X 0x%08X" % (step[1], step[1] + step[2] - 1))
        else:
            lines.append('loadfile "%s"' % step[1])
    lines += ["r", "g", "exit"]
    return "\n".join(lines) + "\n"


def jlink_command(jlink_dir, core, script_path, extra=()):
    info = family(core)
    check_probe(core, "jlink")
    executable = os.path.join(jlink_dir, "JLink.exe" if IS_WINDOWS else "JLinkExe")
    return [executable, "-device", info["jlink_device"], "-if", "SWD",
            "-speed", str(JLINK_SPEED), "-autoconnect", "1", "-NoGui", "1",
            "-ExitOnError", "1"] + list(extra) + ["-CommanderScript", script_path]

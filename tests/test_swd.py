"""
Tests for builder/swd.py: the OpenOCD and J-Link command lines of an SWD
upload and of the bootloader target, and, against the pinned BSP's prebuilt
images, that they write only the bootloader, its flag and the application,
never the settings at the end of the flash.

No probe is needed: nothing here runs a probe tool.

    python -m unittest discover -s tests
"""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(TESTS_DIR), "builder"))
sys.path.insert(0, TESTS_DIR)
import nrf52_dfu  # noqa: E402
import swd  # noqa: E402

STM32_FLAG = "prebuilt/stm32wle5xx_bootloader_active_0x08004000.hex"
STM32_BOOTLOADER = "prebuilt/bootloader_stm32wle5xx.hex"
APOLLO3_BOOTLOADER = "prebuilt/bootloader_apollo3_rak11720.hex"


def fake_bsp(names):
    root = tempfile.mkdtemp(prefix="swd-bsp-")
    for name in names:
        path = os.path.join(root, *name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").close()
    return root


def joined(root, name):
    return os.path.join(root, *name.split("/"))


class FamilyTest(unittest.TestCase):
    def test_probes_per_family(self):
        for probe in ("cmsis-dap", "stlink", "jlink"):
            self.assertEqual(swd.check_probe("STM32WLE", probe), probe)
        self.assertEqual(swd.check_probe("apollo3", "jlink"), "jlink")

    def test_apollo3_takes_jlink_only(self):
        for probe in ("cmsis-dap", "stlink"):
            with self.assertRaisesRegex(swd.SwdError, "jlink over SWD, not %s; PlatformIO's "
                                                      "OpenOCD has no Apollo3 support" % probe):
                swd.check_probe("apollo3", probe)

    def test_family_without_probe_support(self):
        with self.assertRaisesRegex(swd.SwdError, "cannot use a debug probe with nRF5 boards yet"):
            swd.check_probe("nRF5", "cmsis-dap")


class BspFilesTest(unittest.TestCase):
    def test_paths_and_placeholders(self):
        root = fake_bsp([STM32_FLAG, STM32_BOOTLOADER, APOLLO3_BOOTLOADER])
        self.addCleanup(shutil.rmtree, root, True)
        self.assertEqual(swd.bsp_files("STM32WLE", root, {}), {
            "app_images": [joined(root, STM32_FLAG)],
            "bootloader_images": [joined(root, STM32_BOOTLOADER), joined(root, STM32_FLAG)],
        })
        self.assertEqual(swd.bsp_files("apollo3", root, {"build.series": "rak11720"}), {
            "app_images": [],
            "bootloader_images": [joined(root, APOLLO3_BOOTLOADER)],
        })

    def test_missing_file_names_it(self):
        root = fake_bsp([STM32_BOOTLOADER])
        self.addCleanup(shutil.rmtree, root, True)
        with self.assertRaisesRegex(swd.SwdError, "the BSP has no .*stm32wle5xx_bootloader_active"):
            swd.bsp_files("STM32WLE", root, {})


STM32_FILES = {"app_images": ["/bsp/flag.hex"],
               "bootloader_images": ["/bsp/bootloader.hex", "/bsp/flag.hex"]}
APOLLO3_FILES = {"app_images": [], "bootloader_images": ["/bsp/bootloader_apollo3.hex"]}


class StepsTest(unittest.TestCase):
    def test_stm32_app_writes_the_flag_too(self):
        self.assertEqual(swd.app_steps("STM32WLE", "/b/firmware.hex", STM32_FILES),
                         [("write", "/b/firmware.hex"), ("write", "/bsp/flag.hex")])

    def test_apollo3_app_erases_the_flag_page(self):
        self.assertEqual(swd.app_steps("apollo3", "/b/firmware.hex", APOLLO3_FILES),
                         [("erase", 0xFE000, 0x2000), ("write", "/b/firmware.hex")])

    def test_stm32_bootloader(self):
        self.assertEqual(swd.bootloader_steps("STM32WLE", STM32_FILES), [
            ("erase", 0x08000000, 0x6000), ("write", "/bsp/bootloader.hex"),
            ("write", "/bsp/flag.hex")])

    def test_apollo3_bootloader(self):
        self.assertEqual(swd.bootloader_steps("apollo3", APOLLO3_FILES), [
            ("erase", 0xC000, 0x8000), ("erase", 0xFE000, 0x2000),
            ("write", "/bsp/bootloader_apollo3.hex")])

    def test_describe(self):
        self.assertEqual(swd.describe("STM32WLE", swd.bootloader_steps("STM32WLE", STM32_FILES)),
                         ["erase 0x08000000-0x08005FFF", "write bootloader.hex", "write flag.hex"])


class OpenOcdTest(unittest.TestCase):
    def test_stm32_upload_with_cmsis_dap(self):
        steps = swd.app_steps("STM32WLE", "/b/firmware.hex", STM32_FILES)
        with mock.patch.object(swd, "IS_WINDOWS", False):
            args = swd.openocd_command("/pio/tool-openocd", "STM32WLE", "cmsis-dap", steps)
        self.assertEqual(args, [
            os.path.join("/pio/tool-openocd", "bin", "openocd"),
            "-s", os.path.join("/pio/tool-openocd", "openocd", "scripts"),
            "-f", "interface/cmsis-dap.cfg", "-c", "transport select swd",
            "-f", "target/stm32wlx.cfg",
            "-c", "init", "-c", "reset halt",
            "-c", "flash write_image erase {/b/firmware.hex}",
            "-c", "flash write_image erase {/bsp/flag.hex}",
            "-c", "verify_image {/b/firmware.hex}",
            "-c", "verify_image {/bsp/flag.hex}",
            "-c", "reset run", "-c", "shutdown",
        ])

    def test_stlink_and_extra_flags(self):
        steps = swd.app_steps("STM32WLE", "/b/firmware.hex", STM32_FILES)
        args = swd.openocd_command("/o", "STM32WLE", "stlink", steps,
                                   extra=["-c", "adapter speed 1000"])
        self.assertEqual(args[3:12], ["-f", "interface/stlink.cfg", "-c", "transport select hla_swd",
                                      "-f", "target/stm32wlx.cfg", "-c", "adapter speed 1000", "-c"])
        self.assertEqual(args[12], "init")

    def test_bootloader_erases_the_area_first(self):
        steps = swd.bootloader_steps("STM32WLE", STM32_FILES)
        args = swd.openocd_command("/o", "STM32WLE", "cmsis-dap", steps)
        commands = [args[i + 1] for i, a in enumerate(args) if a == "-c"][1:]
        self.assertEqual(commands, [
            "init", "reset halt", "flash erase_address 0x08000000 0x6000",
            "flash write_image erase {/bsp/bootloader.hex}", "flash write_image erase {/bsp/flag.hex}",
            "verify_image {/bsp/bootloader.hex}", "verify_image {/bsp/flag.hex}",
            "reset run", "shutdown"])

    def test_windows_paths(self):
        steps = [("write", "C:\\Users\\Anna Pérez\\proj\\.pio\\build\\rak3172\\firmware.hex")]
        with mock.patch.object(swd, "IS_WINDOWS", True):
            args = swd.openocd_command("C:\\pio\\tool-openocd", "STM32WLE", "cmsis-dap", steps)
        self.assertTrue(args[0].endswith("openocd.exe"))
        self.assertIn("flash write_image erase {C:/Users/Anna Pérez/proj/.pio/build/rak3172/firmware.hex}",
                      args)

    def test_no_openocd_for_apollo3(self):
        with self.assertRaisesRegex(swd.SwdError, "OpenOCD has no Apollo3 support"):
            swd.openocd_command("/o", "apollo3", "cmsis-dap", [])
        with self.assertRaisesRegex(swd.SwdError, "not an OpenOCD probe"):
            swd.openocd_command("/o", "STM32WLE", "jlink", [])


class JLinkTest(unittest.TestCase):
    def test_stm32_upload_script(self):
        steps = swd.app_steps("STM32WLE", "/b/firmware.hex", STM32_FILES)
        self.assertEqual(swd.jlink_script("STM32WLE", steps),
                         'r\nh\nloadfile "/b/firmware.hex"\nloadfile "/bsp/flag.hex"\nr\ng\nexit\n')

    def test_apollo3_upload_script(self):
        steps = swd.app_steps("apollo3", "/b/firmware.hex", APOLLO3_FILES)
        self.assertEqual(swd.jlink_script("apollo3", steps),
                         'r\nh\nerase 0x000FE000 0x000FFFFF\nloadfile "/b/firmware.hex"\nr\ng\nexit\n')

    def test_stm32_bootloader_erase_stops_before_the_application(self):
        # 0x08006000 is the application's first page; the range ends below it.
        script = swd.jlink_script("STM32WLE", swd.bootloader_steps("STM32WLE", STM32_FILES))
        self.assertIn("erase 0x08000000 0x08005FFF\n", script)

    def test_command(self):
        with mock.patch.object(swd, "IS_WINDOWS", False):
            args = swd.jlink_command("/pio/tool-jlink", "apollo3", "/b/upload.jlink", extra=["-ip", "x"])
        self.assertEqual(args, [os.path.join("/pio/tool-jlink", "JLinkExe"), "-device", "AMA3B1KK-KBR",
                                "-if", "SWD", "-speed", "4000", "-autoconnect", "1", "-NoGui", "1",
                                "-ExitOnError", "1", "-ip", "x", "-CommanderScript", "/b/upload.jlink"])
        with mock.patch.object(swd, "IS_WINDOWS", True):
            self.assertTrue(swd.jlink_command("C:\\j", "STM32WLE", "s")[0].endswith("JLink.exe"))


def covered(path):
    """Addresses an Intel HEX file holds data at, as (first, last) ranges."""
    ranges = []
    for address, data in sorted(nrf52_dfu.read_hex(path)):
        end = address + len(data) - 1
        if ranges and ranges[-1][1] + 1 >= address:
            ranges[-1] = (ranges[-1][0], max(ranges[-1][1], end))
        else:
            ranges.append((address, end))
    return ranges


def inside(ranges, area):
    return all(area[0] <= first and last <= area[1] for first, last in ranges)


class PinnedBspTest(unittest.TestCase):
    """The pinned BSP's prebuilt images against the areas swd.py erases."""

    def files(self, family, core, props):
        import bsp_source
        return swd.bsp_files(core, bsp_source.pinned_bsp(family), props)

    def test_stm32(self):
        files = self.files("stm32wle", "STM32WLE", {})
        flag, = files["app_images"]
        bootloader, flag_again = files["bootloader_images"]
        self.assertEqual(flag, flag_again)
        records = nrf52_dfu.read_hex(flag)
        self.assertEqual(records, [(0x08004000, b"\x5a\x5a\x5a\x5a")])
        erase, = swd.FAMILIES["STM32WLE"]["bootloader_erase"]
        area = (erase[0], erase[0] + erase[1] - 1)
        self.assertEqual(area, (0x08000000, 0x08005FFF))  # below the application at 0x08006000
        self.assertTrue(inside(covered(bootloader), area), covered(bootloader))
        # The flag has its 2 KB page to itself: the bootloader writes nothing
        # there, so writing the flag leaves the bootloader as it is.
        self.assertFalse([r for r in covered(bootloader) if r[0] <= 0x080047FF and r[1] >= 0x08004000])

    def test_apollo3(self):
        files = self.files("apollo3", "apollo3", {"build.series": "rak11720"})
        bootloader, = files["bootloader_images"]
        code, flag_page = swd.FAMILIES["apollo3"]["bootloader_erase"]
        self.assertEqual(code[0] + code[1], 0x14000)  # the application's start
        self.assertEqual(flag_page, (0xFE000, 0x2000))
        self.assertEqual(swd.FAMILIES["apollo3"]["app_erase"], [flag_page])
        ranges = covered(bootloader)
        # The code, and the version block in the page at 0xFC000.
        self.assertTrue(inside([r for r in ranges if r[0] < 0x14000], (code[0], 0x13FFF)), ranges)
        self.assertTrue(inside([r for r in ranges if r[0] >= 0x14000], (0xFC000, 0xFDFFF)), ranges)


if __name__ == "__main__":
    unittest.main()

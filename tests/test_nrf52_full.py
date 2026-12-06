"""
Tests for builder/nrf52_full.py.

The reference files in fixtures/nrf52_full/ were made from synthetic inputs
with the tools the RUI3 nRF52 BSP's post-objcopy hooks run, from RAK's Arduino
package index: nrfutil (the pc-nrfutil v6.1.7 tool, which reports itself as
6.1.3) and mergehex 10.15.4:

    nrfutil settings generate --family NRF52840 --start-address 0xFF000
        --application app.hex --application-version 1 --bootloader-version 3
        --bl-settings-version 1 settings.hex
    mergehex -m settings.hex bootloader.hex -o bootloader_merge.hex
    mergehex -m bootloader_merge.hex softdevice.hex app.hex -o full.hex

app.hex has two segments, the second one not a whole number of words long;
bootloader.hex and softdevice.hex only have the shape of the real files (the
same regions, UICR included), not their contents. nrfutil writes LF line
endings and mergehex CRLF; the fixtures are stored with CRLF like every file
in this repository, so the tests compare lines and check the line endings
separately. The files are read as data: no Nordic binary is needed to run them.

    python -m unittest discover -s tests
"""

import os
import shutil
import struct
import sys
import tempfile
import unittest
import zlib

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(TESTS_DIR), "builder"))
sys.path.insert(0, TESTS_DIR)
import nrf52_full as full  # noqa: E402

FIXTURES = os.path.join(TESTS_DIR, "fixtures", "nrf52_full")
SETTINGS = {"start_address": 0xFF000, "app_version": 1, "bl_version": 3, "settings_version": 1}


def fixture(name):
    return os.path.join(FIXTURES, name)


def lines(path):
    with open(path, newline="") as f:
        return f.read().splitlines()


def memory(records):
    return {address + i: b for address, data in records for i, b in enumerate(bytearray(data))}


# The hooks as the resolver gives them for the RAK4631: tool paths the platform
# does not provide expand to nothing, the build folder and image name stay
# SCons variables.
APP_HEX = "$BUILD_DIR/${PROGNAME}.hex"
FULL_HEX = "$BUILD_DIR/${PROGNAME}_full.hex"
BOOTLOADER = "/bsp/prebuilt/bootloader_nrf52840_rak4630.hex"
SOFTDEVICE = "/bsp/prebuilt/s140_nrf52_7.2.0_softdevice.hex"
HOOKS = [
    ["/nrfutil", "settings", "generate", "--family", "NRF52840", "--start-address", "0xFF000",
     "--application", APP_HEX, "--application-version", "1", "--bootloader-version", "3",
     "--bl-settings-version", "1", "$BUILD_DIR/settings.hex"],
    ["/mergehex", "-m", "$BUILD_DIR/settings.hex", BOOTLOADER, "-o", "$BUILD_DIR/bootloader_merge.hex"],
    ["/mergehex", "-m", "$BUILD_DIR/bootloader_merge.hex", SOFTDEVICE, APP_HEX, "-o", FULL_HEX],
]


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nrf52-full-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def path(self, name):
        return os.path.join(self.tmp, name)


class SettingsPageTest(TempDirTest):
    def test_settings_hex_matches_nrfutil(self):
        out = self.path("settings.hex")
        full.make_settings(fixture("app.hex"), out, SETTINGS)
        self.assertEqual(lines(out), lines(fixture("settings.hex")))

    def test_settings_hex_uses_nrfutils_line_endings(self):
        out = self.path("settings.hex")
        full.make_settings(fixture("app.hex"), out, SETTINGS)
        with open(out, "rb") as f:
            data = f.read()
        self.assertNotIn(b"\r", data)
        self.assertTrue(data.endswith(b":00000001FF\n"))

    def test_page_and_backup(self):
        records = full.settings_page(fixture("app.hex"), **SETTINGS)
        self.assertEqual([address for address, _ in records], [0xFE000, 0xFF000])
        self.assertEqual(records[0][1], records[1][1])
        page = records[1][1]
        self.assertEqual(len(page), 0x5C)
        words = struct.unpack("<23I", page)
        self.assertEqual(words[0], zlib.crc32(page[4:]) & 0xFFFFFFFF)
        # settings version, app version, bootloader version, bank layout,
        # current bank, bank 0 size, CRC and code
        self.assertEqual(words[1:6], (1, 1, 3, 0, 0))
        # The application spans 0x27000-0x271A2: 0x1A3 bytes, rounded up to a
        # word as nrfutil does, and the CRC covers the 0xFF padding too.
        self.assertEqual(words[6], 0x1A4)
        image = bytearray(b"\xff" * 0x1A4)
        for address, data in full.read_records(fixture("app.hex")):
            image[address - 0x27000:address - 0x27000 + len(data)] = data
        self.assertEqual(words[7], zlib.crc32(bytes(image)) & 0xFFFFFFFF)
        self.assertEqual(words[8], 1)
        self.assertEqual(words[9:], (0,) * 14)

    def test_other_settings_version_fails(self):
        with self.assertRaisesRegex(full.FullHexError, "settings version 2"):
            full.settings_page(fixture("app.hex"), 0xFF000, 1, 3, settings_version=2)

    def test_empty_application_fails(self):
        empty = self.path("empty.hex")
        with open(empty, "w") as f:
            f.write(":00000001FF\n")
        with self.assertRaisesRegex(full.FullHexError, "no application data"):
            full.settings_page(empty, **SETTINGS)


class MergeTest(TempDirTest):
    PARTS = [full.SETTINGS, fixture("bootloader.hex"), fixture("softdevice.hex"), full.APP]

    def test_full_hex_matches_mergehex(self):
        out = self.path("full.hex")
        full.make_full(fixture("app.hex"), out, SETTINGS, self.PARTS)
        self.assertEqual(lines(out), lines(fixture("full.hex")))
        with open(out, "rb") as f:
            data = f.read()
        self.assertEqual(data.count(b"\r\n"), data.count(b"\n"))  # CRLF, as mergehex writes

    def test_part_order_does_not_change_the_image(self):
        out = self.path("full.hex")
        full.make_full(fixture("app.hex"), out, SETTINGS, list(reversed(self.PARTS)))
        self.assertEqual(lines(out), lines(fixture("full.hex")))

    def test_overlap_fails_even_with_the_same_bytes(self):
        # mergehex refuses any overlap: the parts of a full image never share
        # an address, so one means a file is not what it should be.
        records = full.read_records(fixture("app.hex"))
        for data in (records[0][1][:16], bytes(16)):
            with self.assertRaisesRegex(full.FullHexError, "both hold data at 0x00027000"):
                full.merge([("a.hex", records), ("b.hex", [(0x27000, data)])])

    def test_missing_part_names_the_file(self):
        missing = self.path("missing.hex")
        with self.assertRaisesRegex(full.FullHexError, "missing.hex"):
            full.make_full(fixture("app.hex"), self.path("full.hex"), SETTINGS, [full.APP, missing])

    def test_hex_lines_split_at_16_byte_boundaries_and_64k_pages(self):
        records = [(0xFFF8, bytes(bytearray(range(20)))), (0x10001014, b"\x01\x02")]
        got = full.hex_lines(records)
        self.assertEqual(got, [
            ":020000040000FA",
            ":08FFF8000001020304050607E5",
            ":020000040001F9",
            ":0C00000008090A0B0C0D0E0F1011121352",
            ":020000041000EA",
            ":021014000102D7",
            ":00000001FF",
        ])
        path = self.path("x.hex")
        full.write_hex(path, records, "\n")
        self.assertEqual(memory(full.read_records(path)), memory(records))


class HookTest(unittest.TestCase):
    def test_hooks_of_the_rak4631(self):
        options = full.full_image_options(HOOKS, APP_HEX, FULL_HEX)
        self.assertEqual(options["settings"], SETTINGS)
        self.assertEqual(options["parts"], [full.SETTINGS, BOOTLOADER, SOFTDEVICE, full.APP])

    def test_one_merge_or_windows_tools_give_the_same_parts(self):
        hooks = [
            ["C:\\tools\\nrfutil.exe"] + HOOKS[0][1:],
            ["C:\\tools\\mergehex.exe", "-m", "$BUILD_DIR/settings.hex", BOOTLOADER, SOFTDEVICE,
             APP_HEX, "-o", FULL_HEX],
        ]
        self.assertEqual(full.full_image_options(hooks, APP_HEX, FULL_HEX)["parts"],
                         [full.SETTINGS, BOOTLOADER, SOFTDEVICE, full.APP])

    def test_unknown_settings_option_fails(self):
        hooks = [HOOKS[0][:-1] + ["--no-backup", HOOKS[0][-1]]] + HOOKS[1:]
        with self.assertRaisesRegex(full.FullHexError, "uses `--no-backup`"):
            full.full_image_options(hooks, APP_HEX, FULL_HEX)

    def test_other_family_fails(self):
        hooks = [[a if a != "NRF52840" else "NRF52" for a in HOOKS[0]]] + HOOKS[1:]
        with self.assertRaisesRegex(full.FullHexError, "for NRF52; only NRF52840"):
            full.full_image_options(hooks, APP_HEX, FULL_HEX)

    def test_other_settings_version_fails(self):
        hooks = [HOOKS[0][:-2] + ["2", HOOKS[0][-1]]] + HOOKS[1:]
        with self.assertRaisesRegex(full.FullHexError, "settings version 2"):
            full.full_image_options(hooks, APP_HEX, FULL_HEX)

    def test_missing_option_fails(self):
        hooks = [HOOKS[0][:5] + HOOKS[0][7:]] + HOOKS[1:]  # no --start-address
        with self.assertRaisesRegex(full.FullHexError, "sets no start_address"):
            full.full_image_options(hooks, APP_HEX, FULL_HEX)

    def test_unknown_merge_option_fails(self):
        hooks = HOOKS[:2] + [HOOKS[2][:-2] + ["-q", "-o", FULL_HEX]]
        with self.assertRaisesRegex(full.FullHexError, "uses `-q`"):
            full.full_image_options(hooks, APP_HEX, FULL_HEX)

    def test_unknown_tool_fails(self):
        hooks = HOOKS + [["/nrfjprog", "--program", FULL_HEX]]
        with self.assertRaisesRegex(full.FullHexError, "run `nrfjprog`"):
            full.full_image_options(hooks, APP_HEX, FULL_HEX)

    def test_hooks_that_do_not_write_the_full_image_fail(self):
        with self.assertRaisesRegex(full.FullHexError, "do not write"):
            full.full_image_options(HOOKS[:2], APP_HEX, FULL_HEX)

    def test_settings_for_another_file_fail(self):
        hooks = [[a if a != APP_HEX else "other.hex" for a in HOOKS[0]]] + HOOKS[1:]
        with self.assertRaisesRegex(full.FullHexError, "not the application"):
            full.full_image_options(hooks, APP_HEX, FULL_HEX)

    def test_full_image_without_settings_fails(self):
        hooks = HOOKS[:2] + [["/mergehex", "-m", SOFTDEVICE, APP_HEX, "-o", FULL_HEX]]
        with self.assertRaisesRegex(full.FullHexError, "with its settings page"):
            full.full_image_options(hooks, APP_HEX, FULL_HEX)


class PinnedBspTest(unittest.TestCase):
    """The hooks of the pinned nRF52 BSP, as the framework script reads them."""

    def test_pinned_hooks(self):
        import bsp_source
        import rui3_recipe
        root = bsp_source.pinned_bsp("nrf52")
        bsp = rui3_recipe.Bsp(root)
        for board_id, series in (("WisCoreRAK4631Board", "rak4630"),
                                 ("WisCoreRAK3401Board", "rak3400"),
                                 ("WisTrioRAK5010Board", "rak5010")):
            props, _ = bsp.properties(board_id, arch="nrf52")
            prefix = "recipe.hooks.objcopy.postobjcopy."
            keys = sorted((k for k in props if k.startswith(prefix) and k.endswith(".pattern")),
                          key=lambda k: int(k[len(prefix):-len(".pattern")]))
            options = full.full_image_options(
                [bsp.recipe(k, props) for k in keys],
                bsp.expand("{build.path}/{build.project_name}.hex", props),
                bsp.expand("{build.path}/{build.project_name}_full.hex", props))
            self.assertEqual(options["settings"], SETTINGS, board_id)
            names = [os.path.basename(p) if p not in (full.APP, full.SETTINGS) else p
                     for p in options["parts"]]
            self.assertEqual(names, [full.SETTINGS, "bootloader_nrf52840_%s.hex" % series,
                                     "s140_nrf52_7.2.0_softdevice.hex", full.APP], board_id)


if __name__ == "__main__":
    unittest.main()

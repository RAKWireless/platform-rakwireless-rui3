"""
Tests for tools/elf.py, the ELF reader behind the parity tool's image
comparison.

The format checks run everywhere. The others compile a small program with the
platform's toolchain (toolchain-gccarmnoneeabi 1.90201.191206, found in
PlatformIO's packages folder) and check the reader against the toolchain's own
readelf and nm; they skip when the toolchain is not installed.

    python -m unittest tests.test_elf
"""

import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import elf  # noqa: E402

TOOLCHAIN_VERSION = "1.90201.191206"

# Every kind of symbol the reader has a rule for: data, NOBITS, read-only data,
# a Thumb function and an alias of it, a zero-size label, an absolute symbol
# (--defsym below) and, in the object file, an undefined one.
SOURCE = r"""
int counter = 5;
int zeroed;
const char message[] = "parity";
extern int external_value;
int thumb_func(int x) { return x * 3 + counter; }
int alias_func(int x) __attribute__((alias("thumb_func")));
__asm__(".text\n.global zero_size_label\nzero_size_label:\n");
int entry(void) { return thumb_func(zeroed) + message[0]; }
int uses_external(void) { return external_value; }
"""


def find_toolchain():
    """The bin folder of the platform's toolchain, or None."""
    core = os.environ.get("PLATFORMIO_CORE_DIR") or os.path.join(os.path.expanduser("~"), ".platformio")
    for name in ("toolchain-gccarmnoneeabi@" + TOOLCHAIN_VERSION, "toolchain-gccarmnoneeabi"):
        folder = os.path.join(core, "packages", name)
        try:
            with open(os.path.join(folder, "package.json")) as f:
                if json.load(f).get("version") == TOOLCHAIN_VERSION:
                    return os.path.join(folder, "bin")
        except (OSError, ValueError):
            continue
    return None


def elf_header(ei_class=1, ei_data=1, shoff=0, shnum=0):
    header = bytearray(52)
    header[:4] = b"\x7fELF"
    header[4] = ei_class
    header[5] = ei_data
    struct.pack_into("<I", header, 32, shoff)
    struct.pack_into("<HHH", header, 46, 40, shnum, 0)
    return bytes(header)


class FormatTest(unittest.TestCase):
    def test_not_elf(self):
        with self.assertRaisesRegex(elf.ElfError, "not an ELF"):
            elf.parse_elf(b"MZ" + bytes(60))

    def test_64_bit_refused(self):
        with self.assertRaisesRegex(elf.ElfError, "32-bit"):
            elf.parse_elf(elf_header(ei_class=2))

    def test_big_endian_refused(self):
        with self.assertRaisesRegex(elf.ElfError, "little-endian"):
            elf.parse_elf(elf_header(ei_data=2))

    def test_no_section_headers(self):
        with self.assertRaisesRegex(elf.ElfError, "no section headers"):
            elf.parse_elf(elf_header())

    def test_truncated_section_headers(self):
        with self.assertRaisesRegex(elf.ElfError, "truncated"):
            elf.parse_elf(elf_header(shoff=52, shnum=4))


@unittest.skipUnless(find_toolchain(), "toolchain-gccarmnoneeabi %s is not installed" % TOOLCHAIN_VERSION)
class ToolchainElfTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bin = find_toolchain()
        cls.tmp = tempfile.mkdtemp(prefix="elf-test-")
        source = os.path.join(cls.tmp, "t.c")
        with open(source, "w") as f:
            f.write(SOURCE)
        cls.image = os.path.join(cls.tmp, "t.elf")
        cls.object = os.path.join(cls.tmp, "t.o")
        cls.stripped = os.path.join(cls.tmp, "t-stripped.elf")
        flags = ["-mcpu=cortex-m4", "-mthumb", "-Os"]
        cls.tool("gcc", *flags, "-c", "-o", cls.object, source)
        cls.tool("gcc", *flags, "-nostdlib", "-Wl,-e,entry", "-Wl,-Ttext=0x8000",
                 "-Wl,--defsym,abs_marker=0x1234", "-Wl,--defsym,external_value=0x20000000",
                 "-o", cls.image, source)
        cls.tool("strip", "-o", cls.stripped, cls.image)
        cls.elf = elf.read_elf(cls.image)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def tool(cls, name, *args):
        exe = shutil.which("arm-none-eabi-" + name, path=cls.bin)
        return subprocess.run([exe] + list(args), check=True, stdout=subprocess.PIPE,
                              universal_newlines=True).stdout

    def symbol(self, name, image=None):
        found = [s for s in (image or self.elf).symbols if s.name == name]
        self.assertEqual(len(found), 1, name)
        return found[0]

    def test_sections_match_readelf(self):
        listed = {}
        for line in self.tool("readelf", "-S", "-W", self.image).splitlines():
            m = re.match(r"\s*\[\s*(\d+)\]\s+(\S+)\s+\S+\s+([0-9a-f]+)\s+[0-9a-f]+\s+([0-9a-f]+)"
                         r"\s+[0-9a-f]+\s+([A-Za-z]*)\s", line)
            if m and int(m.group(1)):  # entry 0 is the null section
                listed[int(m.group(1))] = (m.group(2), int(m.group(3), 16), int(m.group(4), 16),
                                           "A" in m.group(5))
        read = {s.index: (s.name, s.addr, s.size, s.alloc) for s in self.elf.sections if s.index}
        self.assertEqual(read, listed)

    def test_relocations_match_readelf(self):
        image = elf.read_elf(self.object)
        allocated = {s.name for s in image.sections if s.alloc}
        listed, patched = [], None
        for line in self.tool("readelf", "-r", "-W", self.object).splitlines():
            m = re.match(r"Relocation section '\.rela?(\S+)'", line)
            if m:
                patched = m.group(1)
                continue
            m = re.match(r"([0-9a-f]{8})\s+([0-9a-f]{8})\s+\S+(?:\s+[0-9a-f]+\s+(\S+))?", line)
            if m and patched in allocated:
                listed.append((patched, int(m.group(1), 16), int(m.group(2), 16) & 0xFF, m.group(3)))
        read = [(s, offset, rtype, target) for s, offset, rtype, target, _ in image.relocations()]
        self.assertTrue(listed)
        self.assertEqual(sorted(read, key=str), sorted(listed, key=str))
        self.assertIn(".text", {r[0] for r in read})
        self.assertIn("external_value", {r[3] for r in read})

    def test_alloc_sections_are_the_image(self):
        # .comment and .ARM.attributes are not loaded, and .noinit is empty.
        self.assertEqual([s.name for s in self.elf.alloc_sections()],
                         [".text", ".rodata", ".data", ".bss"])

    def test_symbols_match_nm(self):
        listed = {}
        for line in self.tool("nm", "-S", self.image).splitlines():
            parts = line.split()
            if len(parts) == 4:
                listed[parts[3]] = (int(parts[0], 16), int(parts[1], 16))
            elif len(parts) == 3:
                listed[parts[2]] = (int(parts[0], 16), 0)
        read = {s.name: (s.address, s.size) for s in self.elf.symbols
                if s.name and s.type not in (elf.STT_FILE, elf.STT_SECTION) and not s.name.startswith("$")}
        self.assertEqual(read, listed)

    def test_thumb_function(self):
        func = self.symbol("thumb_func")
        self.assertTrue(func.thumb)
        self.assertEqual(func.value & 1, 1)
        self.assertEqual(func.address, func.value - 1)
        text = self.elf.section(".text")
        start = func.address - text.addr
        self.assertEqual(self.elf.symbol_bytes(func), text.data[start:start + func.size])
        self.assertEqual(len(self.elf.symbol_bytes(func)), func.size)

    def test_alias_gives_the_same_bytes(self):
        func, alias = self.symbol("thumb_func"), self.symbol("alias_func")
        self.assertEqual((alias.address, alias.size), (func.address, func.size))
        self.assertEqual(self.elf.symbol_bytes(alias), self.elf.symbol_bytes(func))

    def test_data_symbols(self):
        self.assertEqual(self.elf.symbol_bytes(self.symbol("message")), b"parity\0")
        self.assertEqual(self.elf.symbol_bytes(self.symbol("counter")), struct.pack("<i", 5))
        self.assertFalse(self.symbol("message").thumb)

    def test_nobits_symbol_has_no_bytes(self):
        zeroed = self.symbol("zeroed")
        self.assertEqual(zeroed.size, 4)
        self.assertTrue(self.elf.sections[zeroed.shndx].nobits)
        self.assertIsNone(self.elf.symbol_bytes(zeroed))

    def test_zero_size_symbol_has_no_bytes(self):
        label = self.symbol("zero_size_label")
        self.assertEqual(label.size, 0)
        self.assertIsNone(self.elf.symbol_bytes(label))

    def test_absolute_symbol_has_no_bytes(self):
        marker = self.symbol("abs_marker")
        self.assertEqual((marker.shndx, marker.value), (elf.SHN_ABS, 0x1234))
        self.assertIsNone(self.elf.symbol_bytes(marker))

    def test_undefined_symbol_has_no_bytes(self):
        image = elf.read_elf(self.object)
        external = self.symbol("external_value", image)
        self.assertEqual(external.shndx, elf.SHN_UNDEF)
        self.assertIsNone(image.symbol_bytes(external))
        # In an object file the sections start at 0, and symbols still read.
        self.assertEqual(image.symbol_bytes(self.symbol("message", image)), b"parity\0")

    def test_stripped_image(self):
        stripped = elf.read_elf(self.stripped)
        self.assertIsNone(stripped.symbols)
        self.assertEqual([(s.name, s.addr, s.size, s.data) for s in stripped.alloc_sections()],
                         [(s.name, s.addr, s.size, s.data) for s in self.elf.alloc_sections()])


if __name__ == "__main__":
    unittest.main()

"""
Tests for tools/parity.py, the arduino-cli / PlatformIO build comparison. They
need no network, no arduino-cli and no toolchain: the download reads a
file:// folder, and the images and archives are written here. The version.c
round trip also reads the pinned BSPs, and skips without them.

    python -m unittest tests.test_parity
"""

import calendar
import io
import os
import pathlib
import shutil
import stat
import struct
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "builder"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bsp  # noqa: E402
import bsp_source  # noqa: E402
import buildtime  # noqa: E402
import parity  # noqa: E402

STT_OBJECT, STT_FUNC = 1, 2
SHT_PROGBITS, SHT_NOBITS, SHT_REL = 1, 8, 9
R_ARM_THM_JUMP24 = 30
ALLOC, EXEC, WRITE = 0x2, 0x4, 0x1


def build_elf(sections, symbols):
    """ELF32 little-endian ARM bytes. sections: [(name, type, flags, addr,
    data, or size for NOBITS[, name of the section a REL section patches])];
    symbols: [(name, value, size, type, section)], at symbol table index 1
    onwards."""
    extra = [".symtab", ".strtab", ".shstrtab"]
    shstrtab, name_offsets = b"\0", {}
    for name in [s[0] for s in sections] + extra:
        name_offsets[name] = len(shstrtab)
        shstrtab += name.encode() + b"\0"
    index = {s[0]: i + 1 for i, s in enumerate(sections)}
    strtab, entries = b"\0", [bytes(16)]
    for name, value, size, sym_type, section in symbols:
        entries.append(struct.pack("<IIIBBH", len(strtab), value, size, (1 << 4) | sym_type, 0,
                                   index[section]))
        strtab += name.encode() + b"\0"
    symtab = b"".join(entries)
    body = bytearray(52)
    offsets = []
    for content in [b"" if s[1] == SHT_NOBITS else s[4] for s in sections] + [symtab, strtab, shstrtab]:
        offsets.append(len(body))
        body += content
    shoff = len(body)
    headers = [bytes(40)]
    n = len(sections)
    for i, section in enumerate(sections):
        name, sh_type, flags, addr, data = section[:5]
        size = data if sh_type == SHT_NOBITS else len(data)
        link, info = (n + 1, index[section[5]]) if sh_type == SHT_REL else (0, 0)
        headers.append(struct.pack("<10I", name_offsets[name], sh_type, flags, addr, offsets[i], size,
                                   link, info, 4, 8 if sh_type == SHT_REL else 0))
    headers.append(struct.pack("<10I", name_offsets[".symtab"], 2, 0, 0, offsets[n], len(symtab),
                               n + 2, 1, 4, 16))
    headers.append(struct.pack("<10I", name_offsets[".strtab"], 3, 0, 0, offsets[n + 1], len(strtab),
                               0, 0, 1, 0))
    headers.append(struct.pack("<10I", name_offsets[".shstrtab"], 3, 0, 0, offsets[n + 2],
                               len(shstrtab), 0, 0, 1, 0))
    body += b"".join(headers)
    header = bytearray(52)
    header[:7] = b"\x7fELF\x01\x01\x01"
    struct.pack_into("<HHI", header, 16, 2, 40, 1)
    struct.pack_into("<I", header, 32, shoff)
    struct.pack_into("<6H", header, 40, 52, 0, 0, 40, len(headers), n + 3)
    body[:52] = header
    return bytes(body)


def write_archive(path, members):
    """A GNU ar archive with a symbol index, a long-name table and members."""
    long_names = b""
    entries = []
    for name, data in members:
        if len(name) > 15:
            entries.append(("/%d" % len(long_names), data))
            long_names += name.encode() + b"/\n"
        else:
            entries.append((name + "/", data))

    def member(name, data):
        header = "%-16s%-12s%-6s%-6s%-8s%-10d`\n" % (name, 0, 0, 0, 644, len(data))
        return header.encode() + data + (b"\n" if len(data) % 2 else b"")
    out = b"!<arch>\n" + member("/", b"\0\0\0\0")
    if long_names:
        out += member("//", long_names)
    for name, data in entries:
        out += member(name, data)
    with open(path, "wb") as f:
        f.write(out)


class TempTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="parity-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def path(self, *parts):
        return os.path.join(self.tmp, *parts)

    def write(self, rel, text=""):
        path = self.path(*rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        return path


class DownloadTest(TempTest):
    def setUp(self):
        super().setUp()
        quiet = mock.patch.object(parity, "log")
        quiet.start()
        self.addCleanup(quiet.stop)

    def test_asset_per_host(self):
        self.assertIn("Linux_64bit", parity.host_asset("Linux", "x86_64")[0])
        self.assertIn("Linux_ARM64", parity.host_asset("Linux", "aarch64")[0])
        self.assertIn("macOS_ARM64", parity.host_asset("Darwin", "arm64")[0])
        self.assertIn("macOS_64bit", parity.host_asset("Darwin", "x86_64")[0])
        for system, machine in (("Windows", "AMD64"), ("Linux", "armv7l")):
            with self.assertRaisesRegex(parity.Refused, "Linux and macOS"):
                parity.host_asset(system, machine)

    def asset(self, content=b"#!/bin/sh\necho fake arduino-cli\n"):
        name = "arduino-cli_test_Linux_64bit.tar.gz"
        folder = self.path("release")
        os.makedirs(folder, exist_ok=True)
        with tarfile.open(os.path.join(folder, name), "w:gz") as tar:
            for member_name, data in (("LICENSE.txt", b"licence"), ("arduino-cli", content)):
                info = tarfile.TarInfo(member_name)
                info.size, info.mode = len(data), 0o755
                tar.addfile(info, io.BytesIO(data))
        url = pathlib.Path(folder).as_uri() + "/{asset}"
        return name, parity.sha256_file(os.path.join(folder, name)), url

    def test_fetch_checks_the_hash_and_unpacks(self):
        name, digest, url = self.asset()
        with mock.patch.dict(parity.ARDUINO_CLI_ASSETS, {("Linux", "x86_64"): (name, digest)}):
            exe = parity.fetch_arduino_cli(self.path("cache"), url=url, system="Linux", machine="x86_64")
        with open(exe, "rb") as f:
            self.assertIn(b"fake arduino-cli", f.read())
        if os.name != "nt":  # Windows has no execute bit
            self.assertTrue(os.stat(exe).st_mode & stat.S_IXUSR)
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(exe), "LICENSE.txt")))

    def test_fetch_refuses_another_hash(self):
        name, _, url = self.asset()
        with mock.patch.dict(parity.ARDUINO_CLI_ASSETS, {("Linux", "x86_64"): (name, "0" * 64)}):
            with self.assertRaisesRegex(parity.Refused, "not the pinned"):
                parity.fetch_arduino_cli(self.path("cache"), url=url, system="Linux", machine="x86_64")
        folder = os.path.join(self.path("cache"), "arduino-cli-" + parity.ARDUINO_CLI_VERSION)
        self.assertFalse(os.path.exists(os.path.join(folder, "arduino-cli")))
        self.assertEqual(os.listdir(self.path("cache", "downloads")), [])

    def test_fetch_reuses_the_cache(self):
        name, digest, url = self.asset()

        def offline(_):
            raise AssertionError("downloaded again")
        with mock.patch.dict(parity.ARDUINO_CLI_ASSETS, {("Linux", "x86_64"): (name, digest)}):
            first = parity.fetch_arduino_cli(self.path("cache"), url=url, system="Linux", machine="x86_64")
            again = parity.fetch_arduino_cli(self.path("cache"), url=url, system="Linux",
                                             machine="x86_64", opener=offline)
        self.assertEqual(first, again)

    def test_fetch_refuses_an_unsupported_host_before_downloading(self):
        def offline(_):
            raise AssertionError("downloaded")
        with self.assertRaises(parity.Refused):
            parity.fetch_arduino_cli(self.path("cache"), system="Windows", machine="AMD64", opener=offline)


class FoldersTest(TempTest):
    def test_environment(self):
        env = parity.arduino_environment(
            {"PATH": "/bin", "ARDUINO_DIRECTORIES_DATA": "/home/me/.arduino15", "arduino_x": "1",
             "HTTPS_PROXY": "http://proxy:3128"}, "/out/tmp")
        self.assertEqual(env, {"PATH": "/bin", "HTTPS_PROXY": "http://proxy:3128",
                               "ARDUINO_NETWORK_PROXY": "http://proxy:3128", "TMPDIR": "/out/tmp"})
        self.assertNotIn("ARDUINO_NETWORK_PROXY", parity.arduino_environment({}, "/t"))

    def test_config(self):
        text = parity.arduino_config({"data": "/o/d", "downloads": "/o/dl", "user": "/o/u",
                                      "build_cache": "/o/b"})
        for line in ('  data: "/o/d"', '  downloads: "/o/dl"', '  user: "/o/u"', '  path: "/o/b"',
                     "  additional_urls: []"):
            self.assertIn(line, text)

    def test_folder_check(self):
        out, protected = self.path("out"), self.path("home", ".arduino15")
        parity.check_folders({"data": os.path.join(out, "data")}, [out], [protected])
        with self.assertRaisesRegex(parity.Refused, "outside"):
            parity.check_folders({"data": self.path("elsewhere")}, [out], [protected])
        with self.assertRaisesRegex(parity.Refused, "overlaps"):
            parity.check_folders({"data": os.path.join(protected, "x")}, [self.tmp], [protected])
        with self.assertRaisesRegex(parity.Refused, "overlaps"):
            parity.check_folders({"user": self.path("home")}, [self.tmp], [protected])

    def test_manifest_tripwire(self):
        self.write("tree/a.txt", "a")
        self.write("tree/sub/b.txt", "b")
        before = parity.manifest(self.path("tree"))
        self.assertEqual(parity.manifest_changes(before, parity.manifest(self.path("tree"))), [])
        self.write("tree/sub/b.txt", "bb")
        self.write("tree/c.txt", "c")
        os.remove(self.path("tree", "a.txt"))
        self.assertEqual(parity.manifest_changes(before, parity.manifest(self.path("tree"))),
                         ["a.txt", "c.txt", os.path.join("sub", "b.txt")])


class SketchTest(TempTest):
    def test_platformio_project(self):
        self.write("proj/platformio.ini")
        self.write("proj/src/main.cpp", "int x;")
        self.write("proj/lib/README", "")
        folder, name, notes = parity.stage_sketch(self.path("proj"), self.path("staged"))
        self.assertEqual(name, "proj")
        self.assertEqual(sorted(os.listdir(folder)), ["main.cpp", "proj.ino"])
        self.assertEqual(os.path.getsize(os.path.join(folder, "proj.ino")), 0)
        self.assertEqual(len(notes), 2)

    def test_arduino_sketch(self):
        self.write("Blink/Blink.ino", "void setup() {}\nvoid loop() {}\n")
        self.write("Blink/src/util.h", "")
        folder, name, notes = parity.stage_sketch(self.path("Blink"), self.path("staged"))
        self.assertEqual((name, notes), ("Blink", []))
        self.assertTrue(os.path.isfile(os.path.join(folder, "src", "util.h")))

    def test_refusals(self):
        self.write("withlib/platformio.ini")
        self.write("withlib/src/main.cpp")
        self.write("withlib/lib/Mine/mine.h")
        self.write("deep/platformio.ini")
        self.write("deep/src/sub/x.cpp")
        self.write("bad name/platformio.ini")
        self.write("bad name/src/main.cpp")
        self.write("other/helper.ino")
        self.write("empty/readme.txt")
        for folder, message in (("withlib", "lib/"), ("deep", "subfolder"),
                                ("bad name", "not a valid"), ("other", "main file"),
                                ("empty", "neither")):
            with self.assertRaisesRegex(parity.Refused, message):
                parity.stage_sketch(self.path(folder), self.path("staged-" + folder.replace(" ", "")))


class LibraryTest(TempTest):
    def test_staged_and_rendered(self):
        self.write("libs/TinyLib/library.properties", "name=TinyLib\n")
        self.write("libs/TinyLib/src/tiny.h")
        self.write("libs/TinyLib/examples/Demo/Demo.ino")
        staged = parity.stage_libraries([self.path("libs", "TinyLib")], self.path("user", "libraries"))
        self.assertEqual(staged, [self.path("user", "libraries", "TinyLib")])
        self.assertFalse(os.path.exists(os.path.join(staged[0], "examples")))
        text = parity.render_ini("rak4631", "/s", "/b", {}, [], staged)
        self.assertIn("lib_deps =\n    symlink://%s\n" % staged[0], text)
        paths = parity.Paths("/bsp", "/b", "/s", "/tc", libraries_dir=self.path("user", "libraries"))
        self.assertEqual(paths.key(os.path.join(staged[0], "src", "tiny.cpp")), "lib:TinyLib/src/tiny.cpp")

    def test_refusals(self):
        self.write("libs/notalib/readme.txt")
        with self.assertRaisesRegex(parity.Refused, "not an Arduino library"):
            parity.stage_libraries([self.path("libs", "notalib")], self.path("user", "libraries"))
        self.write("a/Same/same.h")
        self.write("b/Same/same.h")
        with self.assertRaisesRegex(parity.Refused, "two libraries"):
            parity.stage_libraries([self.path("a", "Same"), self.path("b", "Same")], self.path("user", "libraries"))


class VersionEpochTest(unittest.TestCase):
    TEMPLATE = '#include "version.h"\n#define BUILD_DATE "20260915"\n#define BUILD_TIME "105644"\n'

    def round_trip(self, text):
        epoch = parity.version_epoch(text)
        self.assertIsNotNone(epoch)
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        template, output = os.path.join(tmp, "version.c"), os.path.join(tmp, "out.c")
        with open(template, "w", encoding="utf-8") as f:
            f.write(text)
        buildtime.generate_version_source(
            template, output, now=buildtime.build_time({"SOURCE_DATE_EPOCH": str(epoch)}))
        with open(output, encoding="utf-8") as f:
            return f.read()

    def test_round_trip(self):
        self.assertEqual(parity.version_epoch(self.TEMPLATE),
                         calendar.timegm((2026, 9, 15, 10, 56, 44, 0, 0, 0)))
        self.assertEqual(self.round_trip(self.TEMPLATE), self.TEMPLATE)

    def test_no_stamp(self):
        self.assertIsNone(parity.version_epoch('#define BUILD_DATE "20260915"\n'))

    def test_every_variant_of_the_pinned_bsps(self):
        checked = 0
        for family in bsp.MCU_FAMILIES:
            for variant, text in sorted(bsp_source.variant_files(family, "version.c").items()):
                with self.subTest(family=family, variant=variant):
                    self.assertEqual(self.round_trip(text), text)
                    checked += 1
        self.assertGreater(checked, 0)


class CompileTest(TempTest):
    def setUp(self):
        super().setUp()
        for folder in ("bsp/cores/X/inc", "bsp/variants/V", "build", "sketch", "tc/bin"):
            os.makedirs(self.path(*folder.split("/")))
        self.paths = parity.Paths(self.path("bsp"), self.path("build"), self.path("sketch"),
                                  self.path("tc"), directory=self.path("build"))

    def unit(self, flags, source="bsp/cores/X/a.c", tool="arm-none-eabi-gcc", removed=()):
        raw = [tool] + flags + ["-c", self.path(*source.split("/")), "-o", self.path("build", "a.o")]
        return parity.parse_compile(raw, self.path(*source.split("/")), None, self.paths, removed=removed,
                                    variant="V")

    def test_dropped_parts(self):
        unit = self.unit(["-MMD", "-MF", "dep.d", "-Os"])
        self.assertEqual(dict(unit.flags), {"-O": ["-Os"]})
        self.assertEqual(unit.key, "bsp:cores/X/a.c")

    def test_defines_as_gcc_reads_them(self):
        unit = self.unit(["-DA=1", "-DB", "-DA=2", "-DC", "-UC", "-DRAK3372+RAK5005-O_V1.0",
                          "-DE=", '-DS="a b"', "-DF(x)=x+1"])
        self.assertEqual(dict(unit.defines), {"A": "2", "B": "1", "RAK3372": "+RAK5005-O_V1.0 1",
                                              "E": "", "S": '"a b"', "F(x)": "x+1"})

    def test_forced_header_read_after_every_d_and_u(self):
        header = self.write("build/defs.h", "/* generated */\n#pragma once\n#define A 3\n#define RAK3372 +RAK5005-O_V1.0 1\n")
        unit = self.unit(["-DA=1", "-include", header, "-UA"])
        self.assertEqual(dict(unit.defines), {"A": "3", "RAK3372": "+RAK5005-O_V1.0 1"})
        self.assertEqual(unit.forced, [])
        # The same macros on the command line compare equal.
        self.assertEqual(parity.compare_units(unit, self.unit(["-DA=3", "-DRAK3372+RAK5005-O_V1.0"])), [])

    def test_other_forced_header_compared_as_a_file(self):
        header = self.write("build/other.h", "#ifdef X\n#define Y\n#endif\n")
        unit = self.unit(["-include", header])
        self.assertEqual(unit.forced, [("-include", "other.h", parity.sha256_file(header))])

    def test_include_folders(self):
        unit = self.unit(["-I" + self.path("bsp", "cores", "X", "inc"), "-I", self.path("missing"),
                          "-I", self.path("bsp", "variants", "V"), "-I", self.path("bsp", "cores", "X", "inc")])
        self.assertEqual(unit.includes, ["-I " + os.path.join("{bsp}", "cores", "X", "inc"),
                                         "-I " + os.path.join("{bsp}", "variants", "V")])
        self.assertEqual(unit.notes["include folders that do not exist, dropped"], 1)
        self.assertEqual(unit.notes["repeated include folders, dropped"], 1)

    def test_flags_compared_per_option(self):
        base = ["-mcpu=cortex-m4", "-mthumb", "-Os", "-fno-rtti", "-u", "_printf_float", "--param", "a=1"]
        moved = ["--param", "a=1", "-Os", "-u", "_printf_float", "-mthumb", "-fno-rtti", "-mcpu=cortex-m4"]
        self.assertEqual(parity.compare_units(self.unit(base), self.unit(moved)), [])
        diffs = parity.compare_units(self.unit(["-O2", "-Os"]), self.unit(["-Os", "-O2"]))
        self.assertEqual(diffs, [("flag", "-O", ["-O2", "-Os"], ["-Os", "-O2"])])
        diffs = parity.compare_units(self.unit(["-frtti"]), self.unit(["-fno-rtti"]))
        self.assertEqual(diffs, [("flag", "-frtti", ["-frtti"], ["-fno-rtti"])])

    def test_compiler_define_and_include_differences(self):
        a = self.unit(["-DA=1", "-I", self.path("bsp", "variants", "V")], tool="arm-none-eabi-gcc")
        b = self.unit(["-DA=2", "-DPLATFORMIO=60119"], tool="arm-none-eabi-g++")
        aspects = [(d[0], d[1]) for d in parity.compare_units(a, b)]
        self.assertEqual(aspects, [("compiler", ""), ("define", "A"), ("define", "PLATFORMIO"),
                                   ("include folders", "")])

    def test_placeholders_and_removed_flags(self):
        mapped = "-fmacro-prefix-map=%s=build" % self.path("build")
        unit = self.unit(["-fmacro-prefix-map=%s=." % self.path("bsp"), mapped,
                          "-DP=\"%s/x\"" % self.path("sketch")], removed=[mapped])
        self.assertEqual(unit.flags["-fmacro-prefix-map"], ["-fmacro-prefix-map={bsp}=."])
        self.assertEqual(unit.defines["P"], '"{sketch}/x"')

    def test_source_keys(self):
        p = self.paths
        self.assertEqual(p.key(self.path("bsp", "variants", "V", "board.c")), "bsp:variants/V/board.c")
        self.assertEqual(p.key(self.path("sketch", "main.cpp")), "sketch:main.cpp")
        self.assertEqual(p.key(self.path("build", "sketch", "x.ino.cpp")), "sketch:x.ino.cpp")
        self.assertEqual(p.key(os.path.join("FrameworkRUI3Version", "version.c"), variant="V"),
                         "bsp:variants/V/version.c")
        self.assertEqual(p.key(self.path("build", "gen.c")), "build:gen.c")
        elsewhere = os.path.abspath(os.path.join(self.tmp, os.pardir, "elsewhere", "x.c"))
        self.assertEqual(p.key(elsewhere), "other:" + elsewhere)
        relative = p.at(self.path("sketch"))
        self.assertEqual(relative.key("main.cpp"), "sketch:main.cpp")


class AcceptedTest(unittest.TestCase):
    def test_warnings(self):
        diff = ("flag", "-w", ["-w"], [])
        self.assertEqual(parity.accepted_unit_difference(diff, "sketch:main.cpp"), ["warnings"])
        self.assertEqual(parity.accepted_unit_difference(diff, "lib:Tiny/src/tiny.cpp"), ["warnings"])
        self.assertEqual(parity.accepted_unit_difference(diff, "bsp:cores/X/a.c"), [])
        self.assertEqual(parity.accepted_unit_difference(("flag", "-w", [], ["-w"]), "sketch:main.cpp"), [])

    def test_platformio_define(self):
        self.assertEqual(parity.accepted_unit_difference(("define", "PLATFORMIO", None, "60119"), "bsp:a.c"),
                         ["platformio-define"])
        self.assertEqual(parity.accepted_unit_difference(("define", "PLATFORMIO", "1", "60119"), "bsp:a.c"), [])
        self.assertEqual(parity.accepted_unit_difference(("define", "OTHER", None, "1"), "bsp:a.c"), [])

    def test_sketch_include(self):
        diff = ("include folders", "", ["-I {bsp}/a"], ["-I {sketch}", "-I {bsp}/a"])
        self.assertEqual(parity.accepted_unit_difference(diff, "sketch:main.cpp"), ["sketch-include"])
        self.assertEqual(parity.accepted_unit_difference(diff, "bsp:a.c"), [])
        moved = ("include folders", "", ["-I {bsp}/a"], ["-I {bsp}/a", "-I {sketch}"])
        self.assertEqual(parity.accepted_unit_difference(moved, "sketch:main.cpp"), [])

    def test_link_save_temps(self):
        self.assertEqual(parity.accepted_link_difference(("link flag", "-save-temps", ["-save-temps"], [])),
                         "link-save-temps")
        self.assertIsNone(parity.accepted_link_difference(("link flag", "-Os", ["-Os"], [])))

    def test_shadowed_core_sources(self):
        keys = ["bsp:cores/nRF5/component/core/mcu/system_nrf52840.c",
                "bsp:cores/nRF5/external/sdk/modules/system_nrf52840.c",
                "bsp:cores/nRF5/app/main.c", "bsp:variants/V/main.c"]
        self.assertEqual(parity.shadowed_sources(keys, "nRF5"),
                         {"bsp:cores/nRF5/component/core/mcu/system_nrf52840.c"})


class LinkTest(TempTest):
    def setUp(self):
        super().setUp()
        for folder in ("bsp/ld", "bsp/lib", "build/core", "sketch", "tc"):
            os.makedirs(self.path(*folder.split("/")))
        self.write("bsp/ld/flash.ld")
        self.write("bsp/lib/libnfc.a")
        self.paths = parity.Paths(self.path("bsp"), self.path("build"), self.path("sketch"), self.path("tc"))

    def link(self, driver, objects, libs, extra=()):
        raw = [driver, "-L" + self.path("bsp", "ld"), "-L", self.path("bsp", "lib"), "-Tflash.ld",
               "-Wl,-Map," + self.path("build", "x.map"), "-o", self.path("build", "x.elf")] + list(extra)
        raw += [self.path("build", o) for o in objects] + libs
        keys = {self.path("build", "a.o"): "sketch:a.cpp", self.path("build", "b.o"): "bsp:variants/V/b.c"}
        return parity.parse_link(raw, self.paths, keys, {"core.a", "libFrameworkRUI3.a"})

    def test_parse(self):
        link = self.link("arm-none-eabi-gcc", ["a.o", "b.o"],
                         ["-Wl,--start-group", "-lc", "-l:libnfc.a", self.path("build", "core", "core.a"),
                          "-Wl,--end-group"], extra=["-Os", "-save-temps"])
        self.assertEqual(link.driver, "arm-none-eabi-gcc")
        self.assertEqual(link.objects, ["sketch:a.cpp", "bsp:variants/V/b.c"])
        self.assertEqual(link.ldscript, os.path.join("{bsp}", "ld", "flash.ld"))
        self.assertEqual(link.libs, ["-Wl,--start-group", "-lc", os.path.join("{bsp}", "lib", "libnfc.a"),
                                     "{core archive}", "-Wl,--end-group"])
        self.assertEqual(dict(link.flags), {"-O": ["-Os"], "-save-temps": ["-save-temps"]})

    def test_compare(self):
        a = self.link("arm-none-eabi-gcc", ["a.o", "b.o"], ["-lc", self.path("build", "core", "core.a")])
        b = self.link("arm-none-eabi-g++", ["b.o", "a.o"], [self.path("build", "core", "core.a"), "-lc"])
        self.assertEqual([d[0] for d in parity.compare_links(a, b)],
                         ["link driver", "object order", "libraries"])
        c = self.link("arm-none-eabi-gcc", ["a.o"], ["-lc", self.path("build", "core", "core.a")])
        self.assertEqual([d[0] for d in parity.compare_links(a, c)], ["objects"])

    def test_archive_members(self):
        long_name = "a_member_with_a_long_name.c.o"
        write_archive(self.path("x.a"), [("one.c.o", b"odd"), (long_name, b"even"), ("two.S.o", b"x")])
        self.assertEqual(parity.archive_members(self.path("x.a")), ["one.c.o", long_name, "two.S.o"])

    def test_core_archive_member_order(self):
        write_archive(self.path("build", "core", "core.a"), [("a.o", b"1"), ("b.o", b"2")])
        write_archive(self.path("build", "libFrameworkRUI3.a"), [("b.o", b"2"), ("a.o", b"1")])
        a = self.link("arm-none-eabi-gcc", [], [self.path("build", "core", "core.a")])
        b = self.link("arm-none-eabi-gcc", [], [self.path("build", "libFrameworkRUI3.a")])
        self.assertEqual(parity.compare_links(a, b),
                         [("core archive member order", "", ["a.o", "b.o"], ["b.o", "a.o"])])


class LayoutTest(TempTest):
    def test_layout_form(self):
        form = parity.layout_form
        self.assertTrue(form(("link driver", "", "arm-none-eabi-gcc", "arm-none-eabi-g++"), [], set()))
        self.assertFalse(form(("link driver", "", "arm-none-eabi-gcc", "clang"), [], set()))
        self.assertTrue(form(("object order", "", ["a", "b"], ["b", "a"]), [], set()))
        self.assertTrue(form(("core archive member order", "", ["a.o", "b.o"], ["b.o", "a.o"]), [], set()))
        self.assertFalse(form(("core archive members", "", ["a.o"], ["b.o"]), [], set()))
        objects = ("objects", "", ["sketch:a.cpp", "lib:L/l.cpp", "bsp:v.c"], ["bsp:v.c", "sketch:a.cpp"])
        self.assertTrue(form(objects, ["lib:L/l.cpp"], set()))
        self.assertFalse(form(objects, [], set()))
        libraries = ("libraries", "", ["-lc", "{core archive}"], ["{build}/lib1/libL.a", "{core archive}", "-lc"])
        self.assertTrue(form(libraries, [], {"{build}/lib1/libL.a"}))
        self.assertFalse(form(libraries, [], set()))
        for aspect in ("link flag", "linker script", "library folders"):
            self.assertFalse(form((aspect, "", ["x"], ["y"]), [], set()))

    def test_constructors(self):
        sections = [(".text", SHT_PROGBITS, ALLOC | EXEC, 0x1000, bytes(16)),
                     (".init_array", SHT_PROGBITS, ALLOC | WRITE, 0x2000, struct.pack("<3I", 0x1005, 0x1001, 0x1fff))]
        symbols = [("first", 0x1001, 4, STT_FUNC, ".text"), ("second", 0x1005, 4, STT_FUNC, ".text"),
                   ("__init_array_start", 0x2000, 0, 0, ".init_array"),
                   ("__init_array_end", 0x200c, 0, 0, ".init_array")]
        image = parity.elf.parse_elf(build_elf(sections, symbols))
        self.assertEqual(parity.constructors(image), ["second", "first", "0x1fff"])
        empty = [s if s[0] != "__init_array_end" else ("__init_array_end", 0x2000, 0, 0, ".init_array")
                 for s in symbols]
        self.assertEqual(parity.constructors(parity.elf.parse_elf(build_elf(sections, empty))), [])
        without = [s for s in symbols if not s[0].startswith("__init_array")]
        self.assertIsNone(parity.constructors(parity.elf.parse_elf(build_elf(sections, without))))

    def test_map_archive_members(self):
        # An absolute path of this host, written with forward slashes: the
        # parser returns it in the host's own form. A fixed "/tc/..." would not
        # do, since Python 3.13 no longer takes it as absolute on Windows.
        libc = self.path("tc", "lib", "libc_nano.a").replace(os.sep, "/")
        text = ("Archive member included to satisfy reference by file (symbol)\n\n"
                + libc + "(lib_a-aeabi_atexit.o)\n"
                "                              build/main.o (__aeabi_atexit)\n"
                "build/libFrameworkRUI3.a(main.c.o)\n"
                "                              (main)\n"
                "lib/libnfc.a(nfc.o)\n"
                "                              build/main.o (nfc_init)\n\n"
                "Discarded input sections\n\n"
                "/tc/lib/libm.a(not_a_member.o)\n")
        self.write("x.map", text)
        members = parity.map_archive_members(self.path("x.map"), self.path("project"), {"libFrameworkRUI3.a"})
        self.assertEqual(members, {("libc_nano.a", "lib_a-aeabi_atexit.o"): os.path.normpath(libc),
                                   ("libnfc.a", "nfc.o"): self.path("project", "lib", "libnfc.a")})

    def member(self, code, name="__aeabi_atexit"):
        return build_elf([(".text", SHT_PROGBITS, ALLOC | EXEC, 0, code)], [(name, 1, len(code), STT_FUNC, ".text")])

    def relocated(self, target, order=("a", "b")):
        """An object whose code branches to target, through a relocation."""
        symbols = [(name, 1 + 4 * i, 4, STT_FUNC, ".text") for i, name in enumerate(order)]
        rel = struct.pack("<II", 2, ((order.index(target) + 1) << 8) | R_ARM_THM_JUMP24)
        return build_elf([(".text", SHT_PROGBITS, ALLOC | EXEC, 0, bytes(8)),
                          (".rel.text", SHT_REL, 0, 0, rel, ".text")], symbols)

    def test_same_member_compares_relocations(self):
        self.assertEqual(parity.elf.parse_elf(self.relocated("b")).relocations(),
                         [(".text", 2, R_ARM_THM_JUMP24, "b", None)])
        self.assertTrue(parity.same_member(self.relocated("b"), self.relocated("b", order=("b", "a"))))
        self.assertFalse(parity.same_member(self.relocated("b"), self.relocated("a")))

    def test_unused_assembler_defines(self):
        code = b"\x00\xbf"
        with open(self.path("a.o"), "wb") as f:
            f.write(self.member(code))
        with open(self.path("b.o"), "wb") as f:
            f.write(self.member(code))
        with open(self.path("c.o"), "wb") as f:
            f.write(self.member(b"\x01\xbf"))
        extra = [("define", "ARDUINO_BSP_VERSION", None, '"4.3.0"')]
        a, b, c = self.path("a.o"), self.path("b.o"), self.path("c.o")
        self.assertTrue(parity.unused_assembler_defines("assembler", extra, a, b))
        self.assertFalse(parity.unused_assembler_defines("assembler", extra, a, c))
        self.assertFalse(parity.unused_assembler_defines("C", extra, a, b))
        self.assertFalse(parity.unused_assembler_defines("assembler", [("define", "X", "1", None)], a, b))
        self.assertFalse(parity.unused_assembler_defines("assembler", [("flag", "-O", ["-Os"], [])], a, b))
        self.assertFalse(parity.unused_assembler_defines("assembler", [], a, b))
        self.assertFalse(parity.unused_assembler_defines("assembler", extra, a, None))
        self.assertFalse(parity.unused_assembler_defines("assembler", extra, a, self.path("missing.o")))

    def test_same_member(self):
        code = b"\x0b\x46\x01\x46\x18\x46\xff\xf7\xfe\xbf"
        self.assertTrue(parity.same_member(self.member(code), self.member(code)))
        self.assertFalse(parity.same_member(self.member(code), self.member(code[:-1] + b"\x00")))
        self.assertFalse(parity.same_member(self.member(code), self.member(code, "other")))
        self.assertFalse(parity.same_member(self.member(code), b"not an object"))

    def test_pair_members(self):
        code = b"\x0b\x46\x01\x46\x18\x46\xff\xf7\xfe\xbf"
        write_archive(self.path("libc_nano.a"), [("lib_a-aeabi_atexit.o", self.member(code))])
        write_archive(self.path("libstdc++_nano.a"), [("atexit_arm.o", self.member(code)),
                                                       ("other.o", self.member(b"\x00\xbf"))])
        a = {("libc_nano.a", "lib_a-aeabi_atexit.o"): self.path("libc_nano.a")}
        b = {("libstdc++_nano.a", "other.o"): self.path("libstdc++_nano.a"),
             ("libstdc++_nano.a", "atexit_arm.o"): self.path("libstdc++_nano.a")}
        pairs, unpaired = parity.pair_members(sorted(a), sorted(b), a, b)
        self.assertEqual(pairs, [(("libc_nano.a", "lib_a-aeabi_atexit.o"), ("libstdc++_nano.a", "atexit_arm.o"))])
        self.assertEqual(unpaired, [("libstdc++_nano.a", "other.o")])

    def test_archive_entries(self):
        long_name = "a_member_with_a_long_name.c.o"
        write_archive(self.path("x.a"), [("one.c.o", b"odd"), (long_name, b"even")])
        self.assertEqual(parity.archive_entries(self.path("x.a")), [("one.c.o", b"odd"), (long_name, b"even")])

    def test_archive_lines(self):
        self.write("build.log", "$ pio run -v\n"
                   "arm-none-eabi-gcc -o build/a.o -c a.c\n"
                   "arm-none-eabi-ar rcs build/libFrameworkRUI3.a build/F/b.o build/F/a.o\n"
                   "arm-none-eabi-ranlib build/libFrameworkRUI3.a\n"
                   "arm-none-eabi-ar rcs build/lib1/libL.a build/lib1/L/l.o\n")
        self.assertEqual(parity.archive_lines(self.path("build.log")),
                         {"build/libFrameworkRUI3.a": ["build/F/b.o", "build/F/a.o"],
                          "build/lib1/libL.a": ["build/lib1/L/l.o"]})

    def test_library_include(self):
        self.write("libraries/Tiny/src/Tiny.h")
        self.write("bsp/cores/X/Arduino.h")
        paths = parity.Paths(self.path("bsp"), self.path("build"), self.path("sketch"), self.path("tc"),
                             libraries_dir=self.path("libraries"))
        no_clash = parity.header_checker(paths)
        lib, core = "-I {libraries}/Tiny/src", "-I {bsp}/cores/X"
        diff = ("include folders", "", [core, lib], ["-I {sketch}", lib, core])
        self.assertEqual(parity.accepted_unit_difference(diff, "sketch:a.ino.cpp", no_clash),
                         ["sketch-include", "library-include"])
        lib_unit = ("include folders", "", [core, lib], [lib, core])
        self.assertEqual(parity.accepted_unit_difference(lib_unit, "lib:Tiny/src/Tiny.cpp", no_clash),
                         ["library-include"])
        self.assertEqual(parity.accepted_unit_difference(lib_unit, "lib:Tiny/src/Tiny.cpp"), [])
        self.write("bsp/cores/X/Tiny.h")
        self.assertEqual(parity.accepted_unit_difference(lib_unit, "lib:Tiny/src/Tiny.cpp",
                                                         parity.header_checker(paths)), [])


class ImageTest(TempTest):
    def image(self, name, text=b"\x01\x02\x03\x04\x05\x06\x07\x08", bss=16, symbols=None):
        sections = [(".text", SHT_PROGBITS, ALLOC | EXEC, 0x1000, text),
                    (".data", SHT_PROGBITS, ALLOC | WRITE, 0x2000, b"\xaa\xbb"),
                    (".bss", SHT_NOBITS, ALLOC | WRITE, 0x2004, bss),
                    (".comment", SHT_PROGBITS, 0, 0, name.encode())]
        symbols = symbols if symbols is not None else [
            ("func", 0x1001, 4, STT_FUNC, ".text"), ("table", 0x1004, 4, STT_OBJECT, ".text"),
            ("buffer", 0x2004, 16, STT_OBJECT, ".bss")]
        path = self.path(name + ".elf")
        with open(path, "wb") as f:
            f.write(build_elf(sections, symbols))
        return path

    def test_same(self):
        result = parity.compare_images(self.image("a"), self.image("b"))
        self.assertTrue(result["same"])
        self.assertEqual(result["differing_bytes"], 0)
        self.assertEqual([s["name"] for s in result["sections"]], [".text", ".data", ".bss"])

    def test_bytes_and_sizes(self):
        result = parity.compare_images(self.image("a"), self.image("b", text=b"\x01\x02\x03\x04\x05\x06\x07\x09",
                                                                  bss=20))
        self.assertFalse(result["same"])
        self.assertEqual(result["differing_bytes"], 1 + 4)
        self.assertEqual(result["symbols"]["changed"], [("table", 4)])

    def test_symbols_by_name(self):
        many = [("CSWTCH.6", 0x1000, 4, STT_OBJECT, ".text"), ("CSWTCH.6", 0x1004, 2, STT_OBJECT, ".text")]
        reordered = [("CSWTCH.6", 0x1000, 2, STT_OBJECT, ".text"), ("CSWTCH.6", 0x1002, 4, STT_OBJECT, ".text"),
                     ("extra", 0x1006, 2, STT_OBJECT, ".text")]
        result = parity.compare_images(self.image("a", symbols=many), self.image("b", symbols=reordered))
        symbols = result["symbols"]
        self.assertEqual(symbols["resized"], [])
        self.assertEqual(symbols["only_platformio"], ["extra"])
        self.assertEqual(symbols["moved_count"], 1)


class RenderTest(unittest.TestCase):
    def test_fqbn(self):
        self.assertEqual(parity.fqbn("stm32", "Board", {}), "rak_rui_parity:stm32:Board")
        self.assertEqual(parity.fqbn("nrf52", "Board", {"region": "eu868", "debug": "l1"}),
                         "rak_rui_parity:nrf52:Board:region=eu868,debug=l1")

    def test_ini(self):
        text = parity.render_ini("rak3172", "/s/sketch", "/o/build", {"supportcn470": "1"}, ["-DX", "-fy"])
        self.assertIn("src_dir = /s/sketch\nbuild_dir = /o/build\n", text)
        self.assertIn("[env:parity]\nplatform = symlink://%s\nboard = rak3172\n" % parity.PLATFORM_DIR, text)
        self.assertIn("board_build.rui3.supportcn470 = 1\nbuild_flags =\n    -DX\n    -fy\n", text)

    def test_disabled_recipes(self):
        props = {"recipe.hooks.sketch.prebuild.1.pattern": "python3 buildtime.py",
                 "recipe.hooks.sketch.prebuild.1.pattern.windows": "buildtime.exe",
                 "recipe.hooks.objcopy.postobjcopy.1.pattern": "nrfutil",
                 "recipe.objcopy.zip.pattern": "nrfutil pkg",
                 "recipe.objcopy.zip.2.pattern.macosx": "blob",
                 "recipe.objcopy.hex.pattern": "objcopy -O ihex",
                 "recipe.c.combine.pattern": "gcc"}
        self.assertEqual(sorted(parity.disabled_recipes(props)), sorted(
            k for k in props if k.startswith(("recipe.hooks", "recipe.objcopy.zip"))))

    def test_extra_flags_appended(self):
        overrides = parity.extra_flag_overrides({"compiler.cpp.extra_flags": "-DDEBUG",
                                                 "compiler.S.extra_flags": "-DASM"}, ["-fa", "-fb"])
        self.assertEqual(overrides, [("compiler.c.extra_flags", "-fa -fb", ""),
                                     ("compiler.cpp.extra_flags", "-DDEBUG -fa -fb", "-DDEBUG")])

    def test_version_refusals(self):
        parity.check_versions("pkg", "4.3.0+400.3", "4.3.0+400.3", "bsp-v4.3.0_400-3", parity.TOOLCHAIN_VERSION)
        with self.assertRaisesRegex(parity.Refused, "pins 4.3.0"):
            parity.check_versions("pkg", "4.3.0+400", "4.3.0+400.3", "bsp-v4.3.0_400-3", parity.TOOLCHAIN_VERSION)
        with self.assertRaisesRegex(parity.Refused, "compiles with"):
            parity.check_versions("pkg", "4.3.0+400.3", "4.3.0+400.3", "r", "1.70201.0")

    def report(self, differences=(), accepted=()):
        return {"board": "rak3172", "upstream_board": "B", "sketch": "s", "options": {"m": "o"},
                "pio_build_flags": [], "versions": {"arduino-cli": "1.6.0"}, "folders": {"sketch": "/s"},
                "adjustments": ["one"], "accepted": list(accepted), "differences": list(differences),
                "logs": {"arduino": "a.log", "platformio": "p.log"}}

    def test_verdict_and_exit_codes(self):
        self.assertEqual(parity.decide(self.report())["exit"], parity.EXIT_SAME)
        accepted = parity.decide(self.report(accepted=[{"rule": "warnings", "unit": "sketch:a.cpp"}]))
        self.assertEqual((accepted["verdict"], accepted["exit"]),
                         ("same, apart from accepted differences", parity.EXIT_SAME))
        different = parity.decide(self.report(differences=[{"aspect": "link driver", "detail": "",
                                                            "arduino": "gcc", "platformio": "g++"}]))
        self.assertEqual(different["exit"], parity.EXIT_DIFFERENT)
        text = parity.render_report(different)
        self.assertIn("**Verdict: different** (exit 1)", text)
        self.assertIn("- **link driver**", text)

    def test_layout_section(self):
        report = self.report(accepted=[{"rule": "link-layout", "unit": "link: link driver"}])
        report["layout"] = {"equivalent": True, "relinked_same": True, "symbols_same": True,
                            "constructors": {"arduino": ["ctor"], "platformio": ["ctor"]},
                            "constructors_same": True, "members_same": True,
                            "members_swapped": [["libc_nano.a(x.o)", "libstdc++_nano.a(y.o)"]],
                            "members_unpaired": []}
        text = parity.render_report(parity.decide(report))
        self.assertIn("## Layout", text)
        self.assertIn("give PlatformIO's image byte for byte: yes", text)
        self.assertIn("`libc_nano.a(x.o)` (arduino-cli) and `libstdc++_nano.a(y.o)` (PlatformIO)", text)
        self.assertIn("**link-layout**", text)
        report["layout"] = {"equivalent": False, "reason": "arduino-cli built no object for x.o"}
        text = parity.render_report(report)
        self.assertIn("byte for byte: not checked", text)
        self.assertIn("Not shown to be the same code: arduino-cli built no object for x.o.", text)

    def test_list_delta(self):
        self.assertEqual(parity.list_delta(["a", "b", "c"], ["a", "c", "b"]),
                         ["same 3 items in another order; from position 2, arduino-cli: b, c; PlatformIO: c, b"])
        self.assertEqual(parity.list_delta(["a", "b"], ["x", "a", "b"]), ["PlatformIO only, at 1: x"])


if __name__ == "__main__":
    unittest.main()

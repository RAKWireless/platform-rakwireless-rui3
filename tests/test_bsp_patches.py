"""
Tests for tools/bsp_patches.py.

The FUOTA guards are checked by building the 4.x BSPs with SUPPORT_FUOTA;
these tests cover the app.h patch on a small BSP-shaped tree, and check with
the host C preprocessor that a sketch's own app.h no longer replaces the
variant's inside ruiTop.h. They also cover the prune of STM32CubeWL's
Projects/ folder, the #undef before redefined macros and the RAK5010's flag
in boards.txt.

    python -m unittest discover -s tests
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import bsp_patches  # noqa: E402

CORE = "nRF5"
RUITOP = os.path.join("cores", CORE, "component", "rui_v3_api", "ruiTop.h")
HOST_CC = shutil.which("cc") or shutil.which("gcc")


def write(path, text, eol="\n"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="") as f:
        f.write(text.replace("\n", eol))


def read(path):
    with open(path, newline="") as f:
        return f.read()


class VariantAppPatchTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="bsp-patches-")
        self.addCleanup(shutil.rmtree, self.root)
        self.log = []

    def make_bsp(self, eol="\n"):
        write(os.path.join(self.root, RUITOP),
              "#pragma once\n#include \"app.h\"\n#define RUI_TOP 1\n", eol)
        for variant in ("WisCore_RAK4631_Board", "WisCore_RAK3401_Board"):
            write(os.path.join(self.root, "variants", variant, "app.h"),
                  "#define VARIANT_APP \"%s\"\n" % variant, eol)

    def patch(self):
        return bsp_patches.apply_variant_app_patch(self.root, CORE, log=self.log.append)

    def test_ruitop_includes_variant_header(self):
        self.make_bsp()
        changed = self.patch()
        self.assertEqual(sorted(changed), sorted([
            RUITOP,
            os.path.join("variants", "WisCore_RAK3401_Board", "rui3_variant_app.h"),
            os.path.join("variants", "WisCore_RAK4631_Board", "rui3_variant_app.h"),
        ]))
        ruitop = read(os.path.join(self.root, RUITOP))
        self.assertIn('#include "rui3_variant_app.h"\n', ruitop)
        self.assertNotIn('#include "app.h"', ruitop)
        header = read(os.path.join(self.root, "variants", "WisCore_RAK4631_Board", "rui3_variant_app.h"))
        self.assertTrue(header.endswith('#include "app.h"\n'))
        self.assertEqual(self.log, [])

    def test_second_run_changes_nothing(self):
        self.make_bsp()
        self.patch()
        self.assertEqual(self.patch(), [])
        self.assertEqual(self.log, [])

    def test_crlf_ruitop(self):
        self.make_bsp(eol="\r\n")
        self.assertIn(RUITOP, self.patch())
        self.assertIn('#include "rui3_variant_app.h"', read(os.path.join(self.root, RUITOP)))

    def test_variant_without_app_h_is_reported(self):
        self.make_bsp()
        os.makedirs(os.path.join(self.root, "variants", "NoApp_Board"))
        self.patch()
        self.assertFalse(os.path.exists(
            os.path.join(self.root, "variants", "NoApp_Board", "rui3_variant_app.h")))
        self.assertEqual(self.log, ["  warning: variant NoApp_Board has no app.h"])

    def test_upstream_change_is_reported(self):
        write(os.path.join(self.root, RUITOP), "#pragma once\n#include <app.h>\n")
        write(os.path.join(self.root, "variants", "A", "app.h"), "")
        self.patch()
        self.assertEqual(len(self.log), 1)
        self.assertIn("text to patch not found", self.log[0])

    def preprocess(self):
        """Preprocess a sketch the way PlatformIO compiles it: the project's
        include/ and src/ folders come first on the include path, then the BSP's
        core and variant folders, and the sketch has an app.h of its own. The
        sketch includes ruiTop.h, as Arduino.h does."""
        project = os.path.join(self.root, "project")
        write(os.path.join(project, "include", "app.h"), "#define SKETCH_APP 1\n")
        sketch = os.path.join(project, "src", "main.c")
        write(sketch, '#include "ruiTop.h"\n')
        return subprocess.run(
            [HOST_CC, "-E", "-dM",
             "-I", os.path.join(project, "include"),
             "-I", os.path.join(project, "src"),
             "-I", os.path.join(self.root, os.path.dirname(RUITOP)),
             "-I", os.path.join(self.root, "variants", "WisCore_RAK4631_Board"),
             sketch],
            check=True, capture_output=True, text=True).stdout

    @unittest.skipUnless(HOST_CC, "no host C compiler")
    def test_unpatched_bsp_reaches_sketch_app_h(self):
        self.make_bsp()
        out = self.preprocess()
        self.assertIn("SKETCH_APP", out)
        self.assertNotIn("VARIANT_APP", out)

    @unittest.skipUnless(HOST_CC, "no host C compiler")
    def test_patched_bsp_reaches_variant_app_h(self):
        self.make_bsp()
        self.patch()
        out = self.preprocess()
        self.assertIn('#define VARIANT_APP "WisCore_RAK4631_Board"', out)
        self.assertNotIn("SKETCH_APP", out)


CUBEWL = os.path.join("cores", "STM32WLE", "external", "STM32CubeWL")
PROJECTS = os.path.join(CUBEWL, "Projects")


class PruneTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="bsp-prune-")
        self.addCleanup(shutil.rmtree, self.root)
        self.log = []

    def make_stm32(self):
        for rel in (os.path.join(PROJECTS, "Release_Notes.html"),
                    os.path.join(PROJECTS, "NUCLEO-WL55JC", "Examples", "LICENSE.md"),
                    os.path.join(PROJECTS, "NUCLEO-WL55JC", "Examples", "ADC", "EWARM", "Project.ewp"),
                    os.path.join(CUBEWL, "LICENSE.md"),
                    os.path.join(CUBEWL, "Drivers", "STM32WLxx_HAL_Driver", "LICENSE.md"),
                    os.path.join(CUBEWL, "Drivers", "STM32WLxx_HAL_Driver", "Src", "hal.c")):
            write(os.path.join(self.root, rel), "x\n")

    def remaining(self):
        return sorted(os.path.relpath(os.path.join(d, f), self.root)
                      for d, _, names in os.walk(self.root) for f in names)

    def test_removes_projects_only(self):
        self.make_stm32()
        removed = bsp_patches.prune_unused(self.root, "STM32WLE", log=self.log.append)
        self.assertEqual(removed, [PROJECTS])
        self.assertEqual(self.log, ["  removed %s (3 files)" % PROJECTS])
        self.assertEqual(self.remaining(), sorted([
            os.path.join(CUBEWL, "LICENSE.md"),
            os.path.join(CUBEWL, "Drivers", "STM32WLxx_HAL_Driver", "LICENSE.md"),
            os.path.join(CUBEWL, "Drivers", "STM32WLxx_HAL_Driver", "Src", "hal.c"),
        ]))

    def test_other_cores_are_left_alone(self):
        self.make_stm32()
        for core in ("nRF5", "apollo3"):
            self.assertEqual(bsp_patches.prune_unused(self.root, core, log=self.log.append), [])
        self.assertEqual(self.log, [])
        self.assertTrue(os.path.isdir(os.path.join(self.root, PROJECTS)))

    def test_missing_folder_is_reported(self):
        write(os.path.join(self.root, CUBEWL, "LICENSE.md"), "x\n")
        self.assertEqual(bsp_patches.prune_unused(self.root, "STM32WLE", log=self.log.append), [])
        self.assertEqual(self.log, ["  warning: folder to prune not found: %s" % PROJECTS])

    def test_apply_all_prunes(self):
        self.make_stm32()
        bsp_patches.apply_all(self.root, "STM32WLE", log=self.log.append)
        self.assertFalse(os.path.exists(os.path.join(self.root, PROJECTS)))
        self.assertIn("  removed %s (3 files)" % PROJECTS, self.log)

    def test_prune_has_a_note(self):
        self.assertTrue(any("Projects/" in name for name, _ in bsp_patches.PATCH_NOTES))


STM32_API = os.path.join("cores", "STM32WLE", "component", "rui_v3_api")
WSTRING = os.path.join(STM32_API, "WString.h")
VARIANT_MACROS = ("NUM_ANALOG_INPUTS", "PIN_SPI_MISO", "PIN_SPI_MOSI", "PIN_SPI_SCK",
                  "PIN_WIRE_SDA", "PIN_WIRE_SCL")


class RedefinitionPatchTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="bsp-redef-")
        self.addCleanup(shutil.rmtree, self.root)
        self.log = []

    def make_stm32(self, eol="\n"):
        write(os.path.join(self.root, WSTRING),
              "#pragma once\n#define strncpy_P(dest, src, size) strncpy((dest), (src), (size))\n"
              "#define PGM_P const char *\n", eol)
        write(os.path.join(self.root, STM32_API, "ruiTop.h"),
              "#include \"variant.h\"\n  #  define LED_BUILTIN GREEN_LED\n", eol)
        for variant in ("WisDuo_A_Board", "WisDuo_B_Board"):
            write(os.path.join(self.root, "variants", variant, "variant.h"),
                  "".join("#define %s 1\n" % name for name in VARIANT_MACROS) + "#define LED_BUILTIN PIN_LED1\n", eol)

    def patch(self):
        return bsp_patches.apply_redefinition_patches(self.root, "STM32WLE", log=self.log.append)

    def test_undef_goes_before_each_listed_define(self):
        self.make_stm32()
        changed = self.patch()
        self.assertEqual(len(changed), 4)
        self.assertEqual(self.log, [])
        self.assertEqual(read(os.path.join(self.root, WSTRING)),
                         "#pragma once\n#undef strncpy_P\n"
                         "#define strncpy_P(dest, src, size) strncpy((dest), (src), (size))\n"
                         "#define PGM_P const char *\n")
        self.assertEqual(read(os.path.join(self.root, STM32_API, "ruiTop.h")),
                         "#include \"variant.h\"\n  #undef LED_BUILTIN\n  #  define LED_BUILTIN GREEN_LED\n")
        variant = read(os.path.join(self.root, "variants", "WisDuo_B_Board", "variant.h"))
        for name in VARIANT_MACROS:
            self.assertIn("#undef %s\n#define %s 1\n" % (name, name), variant)
        # The variant's LED_BUILTIN is the first definition, so it is left as it is.
        self.assertNotIn("#undef LED_BUILTIN", variant)

    def test_second_run_changes_nothing(self):
        self.make_stm32()
        self.patch()
        before = read(os.path.join(self.root, WSTRING))
        self.assertEqual(self.patch(), [])
        self.assertEqual(read(os.path.join(self.root, WSTRING)), before)

    def test_crlf_files_keep_crlf(self):
        self.make_stm32(eol="\r\n")
        self.patch()
        text = read(os.path.join(self.root, WSTRING))
        self.assertIn("#undef strncpy_P\r\n#define strncpy_P", text)
        self.assertEqual(text.count("\n"), text.count("\r\n"))

    def test_upstream_changes_are_reported(self):
        write(os.path.join(self.root, WSTRING), "#pragma once\n")
        self.patch()
        self.assertIn("  warning: %s: no #define strncpy_P to patch" % WSTRING, self.log)
        self.assertIn("  warning: patch target not found: variants/*/variant.h", self.log)

    def test_other_cores_are_left_alone(self):
        self.make_stm32()
        before = read(os.path.join(self.root, WSTRING))
        for core in ("nRF5", "apollo3"):
            bsp_patches.apply_redefinition_patches(self.root, core, log=self.log.append)
        self.assertEqual(read(os.path.join(self.root, WSTRING)), before)

    @unittest.skipUnless(HOST_CC, "no host C compiler")
    def test_same_macros_without_the_warning(self):
        self.make_stm32()
        api = os.path.join(self.root, STM32_API)
        variant = os.path.join(self.root, "variants", "WisDuo_A_Board")
        source = os.path.join(self.root, "sketch.c")
        write(source, "#include \"variant.h\"\n#include \"ruiTop.h\"\n#include \"WString.h\"\n")

        def preprocess():
            # GCC reports redefinitions with -E, but not with -E -dM. LC_ALL=C
            # keeps its messages in English, with plain quotes.
            command = [HOST_CC, "-E", "-I", api, "-I", variant, source]
            env = dict(os.environ, LC_ALL="C")
            warnings = subprocess.run(command, capture_output=True, text=True, env=env)
            result = subprocess.run(command + ["-dM"], capture_output=True, text=True, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            macros = sorted(line for line in result.stdout.splitlines()
                            if line.split()[1].split("(")[0] in VARIANT_MACROS + ("LED_BUILTIN", "strncpy_P"))
            return macros, warnings.stderr

        macros, warnings = preprocess()
        # GCC 9 says "LED_BUILTIN" redefined, newer GCCs quote the name with
        # single quotes, and clang (cc on macOS) says 'LED_BUILTIN' macro
        # redefined.
        self.assertRegex(warnings, r"LED_BUILTIN\W+(macro\s+)?redefined")
        self.patch()
        patched, warnings = preprocess()
        self.assertEqual(patched, macros)
        self.assertNotIn("redefined", warnings)
        self.assertIn("#define LED_BUILTIN GREEN_LED", patched)

    def test_apply_all_patches_redefinitions(self):
        self.make_stm32()
        bsp_patches.apply_all(self.root, "STM32WLE", log=self.log.append)
        self.assertIn("#undef strncpy_P", read(os.path.join(self.root, WSTRING)))

    def test_redefinitions_have_a_note(self):
        self.assertTrue(any("redefinition" in name.lower() for name, _ in bsp_patches.PATCH_NOTES))


BOARDS_TXT = (
    "WisCoreRAK4631Board.name=WisBlock Core RAK4631 Board\n"
    "WisCoreRAK4631Board.build.flags.feature=-DSOFT_SE -DLORA_STACK_104\n"
    "WisTrioRAK5010Board.name=WisTrio Cellular RAK5010 Board\n"
    "WisTrioRAK5010Board.build.flags.feature=-DLORA_STACK_104 -DNO_LORA_SUPPORT -DSUPPORT_AT\n"
    "WisTrioRAK5010Board.build.sd_fwid=0x0100\n"
)
RAK5010_FEATURE = "WisTrioRAK5010Board.build.flags.feature=-DLORA_STACK_104 -DNO_LORA_SUPPORT -DSUPPORT_AT"
ALREADY = ("  warning: boards.txt already passes -DSOFT_SE for WisTrioRAK5010Board; "
           "remove this patch when pinning this tag")


class BoardFlagPatchTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="bsp-flags-")
        self.addCleanup(shutil.rmtree, self.root)
        self.log = []
        self.path = os.path.join(self.root, "boards.txt")

    def patch(self, core=CORE):
        return bsp_patches.apply_board_flag_patches(self.root, core, log=self.log.append)

    def test_flag_is_appended_to_the_rak5010_feature_line_only(self):
        write(self.path, BOARDS_TXT)
        self.assertEqual(self.patch(), ["boards.txt"])
        self.assertEqual(self.log, [])
        self.assertEqual(read(self.path), BOARDS_TXT.replace(RAK5010_FEATURE, RAK5010_FEATURE + " -DSOFT_SE"))

    def test_line_endings_and_other_bytes_are_kept(self):
        write(self.path, BOARDS_TXT, eol="\r\n")
        with open(self.path, "ab") as f:
            f.write(b"WisTrioRAK5010Board.vid.0=Caf\xe9\r\nlast=line without an ending")
        with open(self.path, "rb") as f:
            before = f.read()
        self.patch()
        with open(self.path, "rb") as f:
            after = f.read()
        feature = RAK5010_FEATURE.encode()
        self.assertEqual(after, before.replace(feature + b"\r\n", feature + b" -DSOFT_SE\r\n"))

    def test_feature_line_without_a_line_ending(self):
        write(self.path, RAK5010_FEATURE)
        self.patch()
        self.assertEqual(read(self.path), RAK5010_FEATURE + " -DSOFT_SE")

    def test_second_run_changes_nothing(self):
        write(self.path, BOARDS_TXT)
        self.patch()
        before = read(self.path)
        self.assertEqual(self.patch(), [])
        self.assertEqual(read(self.path), before)
        self.assertEqual(self.log, [ALREADY])

    def test_upstream_flag_is_reported_and_left_alone(self):
        for text in (BOARDS_TXT.replace("feature=-DLORA_STACK_104 -DNO", "feature=-DSOFT_SE -DLORA_STACK_104 -DNO"),
                     BOARDS_TXT + "WisTrioRAK5010Board.build.extra_flags=-DSOFT_SE\n"):
            self.log.clear()
            write(self.path, text)
            self.assertEqual(self.patch(), [])
            self.assertEqual(read(self.path), text)
            self.assertEqual(self.log, [ALREADY])

    def test_a_longer_flag_is_not_the_flag(self):
        write(self.path, BOARDS_TXT.replace("-DSUPPORT_AT", "-DSUPPORT_AT -DSOFT_SE_EXTRA"))
        self.patch()
        self.assertIn("-DSOFT_SE_EXTRA -DSOFT_SE\n", read(self.path))

    def test_missing_or_repeated_line_stops_the_packaging(self):
        feature = RAK5010_FEATURE + "\n"
        for text in (BOARDS_TXT.replace(feature, ""), BOARDS_TXT + feature):
            write(self.path, text)
            with self.assertRaises(SystemExit) as raised:
                self.patch()
            self.assertIn("WisTrioRAK5010Board.build.flags.feature=", str(raised.exception))
            self.assertEqual(read(self.path), text)

    def test_missing_boards_txt_stops_the_packaging(self):
        with self.assertRaises(SystemExit):
            self.patch()

    def test_other_cores_are_left_alone(self):
        for core in ("STM32WLE", "apollo3"):
            self.assertEqual(self.patch(core), [])
        write(self.path, BOARDS_TXT)
        for core in ("STM32WLE", "apollo3"):
            self.assertEqual(self.patch(core), [])
        self.assertEqual(read(self.path), BOARDS_TXT)

    def test_apply_all_adds_the_flag(self):
        write(self.path, BOARDS_TXT)
        self.assertIn("boards.txt", bsp_patches.apply_all(self.root, CORE, log=self.log.append))
        self.assertIn(RAK5010_FEATURE + " -DSOFT_SE\n", read(self.path))

    def test_flag_has_a_note(self):
        self.assertTrue(any("SOFT_SE" in name for name, _ in bsp_patches.PATCH_NOTES))


if __name__ == "__main__":
    unittest.main()

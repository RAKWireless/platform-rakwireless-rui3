"""
Tests for builder/rui3_recipe.py, the resolver that turns a RUI3 BSP's
platform.txt and boards.txt into compiler and linker settings. They run on a
small hand-written BSP (tests/fixtures/rui3_bsp, laid out by
recipe_fixture.py), each test pinning one rule: menu options, placeholder
expansion, host-specific properties, defines, include folders, libraries and
warning flags. test_rui3_snapshot.py checks the real BSPs.

    python -m unittest discover -s tests
"""

import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "builder"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rui3_recipe  # noqa: E402
from recipe_fixture import make_bsp  # noqa: E402


class FixtureTest(unittest.TestCase):
    missing = ()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.root = make_bsp(self.tmp, missing=self.missing)
        self.bsp = rui3_recipe.Bsp(self.root)

    def path(self, *parts):
        return os.path.normpath(os.path.join(self.root, *parts))

    def resolve(self, board="alpha", selections=None, **kwargs):
        return self.bsp.resolve(board, selections, arch="fixture", **kwargs)


class OptionsTest(FixtureTest):
    def test_the_first_option_is_the_default(self):
        self.assertEqual(dict(self.bsp.select("alpha")), {"region": "us915", "debug": "release"})
        self.assertIn(("REGION_US915", None), self.resolve().defines)

    def test_an_option_matches_by_id_or_label_in_any_case(self):
        for value in ("eu868", "EU868", "eu868 (europe)", "EU868 (Europe)"):
            with self.subTest(value=value):
                self.assertEqual(self.bsp.select("alpha", {"region": value})["region"], "eu868")
        self.assertEqual(self.bsp.select("alpha", {"debug": "VERBOSE LOGGING"})["debug"], "verbose")

    def test_menu_names_match_in_any_case(self):
        # PlatformIO lowercases the option names it reads from platformio.ini.
        self.assertEqual(self.bsp.select("alpha", {"REGION": "eu868"})["region"], "eu868")

    def test_an_unknown_menu_lists_the_board_s_menus(self):
        with self.assertRaises(rui3_recipe.RecipeError) as ctx:
            self.bsp.select("alpha", {"band": "eu868"})
        self.assertIn("unknown RUI3 option 'band' for board alpha; available: region, debug",
                      str(ctx.exception))

    def test_an_invalid_value_lists_every_option_with_its_label(self):
        with self.assertRaises(rui3_recipe.RecipeError) as ctx:
            self.bsp.select("alpha", {"region": "as923"})
        self.assertIn("invalid value 'as923' for RUI3 option 'region' (LoRaWAN Region); "
                      "use one of: us915 (US915); eu868 (EU868 (Europe))", str(ctx.exception))

    def test_a_board_has_only_its_own_menus(self):
        menus = self.bsp.menus("beta")
        self.assertEqual(list(menus), ["region"])
        self.assertEqual(list(menus["region"].options), ["as923"])
        with self.assertRaises(rui3_recipe.RecipeError):
            self.bsp.select("beta", {"debug": "verbose"})

    def test_an_option_adds_its_properties(self):
        cfg = self.resolve(selections={"region": "eu868", "debug": "verbose"})
        self.assertIn(("REGION_EU868", None), cfg.defines)
        self.assertNotIn(("REGION_US915", None), cfg.defines)
        self.assertIn(("DEBUG_LEVEL", "2"), cfg.defines)

    def test_an_option_overrides_the_board_s_properties(self):
        self.assertIn(("F_CPU", "64000000L"), self.resolve().defines)
        self.assertIn(("F_CPU", "48000000L"), self.resolve(selections={"debug": "verbose"}).defines)

    def test_an_unknown_board_fails(self):
        with self.assertRaises(rui3_recipe.RecipeError) as ctx:
            self.resolve("gamma")
        self.assertIn("board 'gamma' is not defined", str(ctx.exception))

    def test_board_ids(self):
        self.assertEqual(self.bsp.board_ids(), ["alpha", "beta"])


class PlaceholderTest(FixtureTest):
    def test_nested_placeholders_expand(self):
        # compiler.c.flags names compiler.common.flags, which names build.mcu.
        self.assertEqual(self.resolve().ccflags[:2], ["-mcpu=cortex-m4", "-mthumb"])
        self.assertEqual(self.resolve("beta").ccflags[:2], ["-mcpu=cortex-m0plus", "-mthumb"])

    def test_scons_variables_are_left_alone(self):
        linkflags = self.resolve().linkflags
        self.assertIn("-Wl,--defsym=STACK=${STACK_SIZE}", linkflags)
        # The build folder and program name become SCons variables by default.
        self.assertIn("-Wl,-Map,$BUILD_DIR/${PROGNAME}.map", linkflags)

    def test_build_path_and_project_name_can_be_given(self):
        cfg = self.resolve(build_path="/out", project_name="app")
        self.assertIn("-Wl,-Map,/out/app.map", cfg.linkflags)

    def test_an_undefined_placeholder_is_empty_and_recorded(self):
        cfg = self.resolve()
        self.assertEqual(cfg.unresolved, {"fixture.undefined"})
        self.assertFalse(any("fixture.undefined" in flag for flag in cfg.ccflags + cfg.cflags))

    def test_recursive_expansion_fails(self):
        with self.assertRaises(rui3_recipe.RecipeError) as ctx:
            self.bsp.expand("{a}", {"a": "x{b}", "b": "{a}"})
        self.assertIn("recursive property expansion", str(ctx.exception))

    def test_tool_paths_fill_the_runtime_tools(self):
        props, _ = self.bsp.properties("alpha", tool_paths={"arm-none-eabi-gcc": "/opt/gcc"})
        self.assertEqual(props["runtime.tools.arm-none-eabi-gcc.path"], "/opt/gcc")
        # The command itself comes from PlatformIO's toolchain, not compiler.path.
        self.assertEqual(props["compiler.path"], "")

    def test_runtime_values(self):
        props, _ = self.bsp.properties("alpha", arch="fixture")
        root = self.root.replace("\\", "/")
        self.assertEqual(props["runtime.platform.path"], root)
        self.assertEqual(props["build.core.path"], root + "/cores/fixturecore")
        self.assertEqual(props["build.variant.path"], root + "/variants/alpha_variant")
        self.assertEqual(props["build.arch"], "FIXTURE")
        self.assertEqual(props["runtime.ide.version"], rui3_recipe.ARDUINO_IDE_VERSION)
        self.assertEqual(self.bsp.properties("beta")[0]["build.variant.path"], "")

    def test_host_specific_properties(self):
        for host_os, name in (("linux", "generic"), ("windows", "win"), ("macosx", "mac")):
            with self.subTest(host_os=host_os):
                defines = self.resolve(host_os=host_os).defines
                self.assertIn(("HOST_NAME", name), defines)
                self.assertIn(("RUNTIME_OS", host_os), defines)

    def test_the_default_host_is_this_machine(self):
        self.assertEqual(self.resolve().defines, self.resolve(host_os=rui3_recipe._HOST_OS).defines)


class DefineTest(FixtureTest):
    def setUp(self):
        super(DefineTest, self).setUp()
        self.cfg = self.resolve()
        self.names = [name for name, _ in self.cfg.defines]

    def test_a_later_define_replaces_an_earlier_one(self):
        self.assertEqual(self.names.count("REPLACED"), 1)
        self.assertIn(("REPLACED", "2"), self.cfg.defines)

    def test_an_undefine_removes_an_earlier_define(self):
        self.assertNotIn("TEMPORARY", self.names)
        self.assertNotIn("-UTEMPORARY", self.cfg.ccflags)

    def test_undefining_a_builtin_is_kept_as_a_flag(self):
        self.assertIn("-UBUILTIN_MACRO", self.cfg.ccflags)

    def test_values_keep_their_quotes_and_equals_signs(self):
        self.assertIn(("QUOTED", '"two words"'), self.cfg.defines)
        self.assertIn(("EQUATION", "a=b"), self.cfg.defines)

    def test_defines_that_differ_between_c_and_cpp_stay_apart(self):
        self.assertEqual([f for f in self.cfg.cflags if f.startswith("-D")], ["-DC_ONLY", "-DLANG_VALUE=1"])
        self.assertEqual([f for f in self.cfg.cxxflags if f.startswith("-D")], ["-DCPP_ONLY", "-DLANG_VALUE=2"])
        for name in ("C_ONLY", "CPP_ONLY", "LANG_VALUE"):
            self.assertNotIn(name, self.names)

    def test_shared_defines_in_order(self):
        self.assertEqual(self.names, [
            "F_CPU", "ARDUINO", "ARDUINO_FIXTURE_ALPHA", "ARDUINO_ARCH_FIXTURE", "REPLACED",
            "QUOTED", "EQUATION", "HOST_NAME", "RUNTIME_OS", "REGION_US915"])


class FlagTest(FixtureTest):
    def test_compile_flags_by_language(self):
        cfg = self.resolve()
        self.assertEqual(cfg.ccflags, ["-mcpu=cortex-m4", "-mthumb", "-g", "-ffunction-sections",
                                       "-UBUILTIN_MACRO"])
        self.assertEqual(cfg.cflags, ["-std=gnu11", "-DC_ONLY", "-DLANG_VALUE=1"])
        self.assertEqual(cfg.cxxflags, ["-std=gnu++11", "-fno-rtti", "--param", "max-inline-insns-single=500",
                                        "-DCPP_ONLY", "-DLANG_VALUE=2"])
        self.assertEqual(cfg.asflags, ["-g", "-x", "assembler-with-cpp", "-Wa,--noexecstack"])

    def test_options_the_build_handles_itself_are_dropped(self):
        cfg = self.resolve()
        compile_flags = cfg.ccflags + cfg.cflags + cfg.cxxflags + cfg.asflags
        for flag in ("-c", "-MMD", "-o"):
            self.assertNotIn(flag, compile_flags)
        self.assertFalse(any("@@" in flag for flag in compile_flags + cfg.linkflags))
        for flag in ("-save-temps", "-Wl,--start-group", "-Wl,--end-group", "-o"):
            self.assertNotIn(flag, cfg.linkflags)

    def test_warning_flags_are_kept_apart(self):
        cfg = self.resolve()
        self.assertEqual(cfg.warning_flags, ["-w", "-Wno-unused"])
        for flag in cfg.warning_flags:
            self.assertNotIn(flag, cfg.ccflags + cfg.cflags + cfg.cxxflags)
        # -Wl, and -Wa, pass options on; they are not warnings.
        self.assertIn("-Wl,--gc-sections", cfg.linkflags)
        self.assertIn("-Wa,--noexecstack", cfg.asflags)

    def test_link_flags(self):
        self.assertEqual(self.resolve().linkflags, [
            "-Os", "-Wl,--gc-sections", "-Wl,-Map,$BUILD_DIR/${PROGNAME}.map",
            "-Wl,--defsym=STACK=${STACK_SIZE}", "--specs=nano.specs"])


class IncludeAndLibraryTest(FixtureTest):
    def test_include_folders_in_order_without_missing_or_repeated_ones(self):
        core = self.path("cores", "fixturecore")
        self.assertEqual(self.resolve().cpppath, [core, self.path("variants", "alpha_variant"),
                                                  os.path.join(core, "extra")])
        self.assertEqual(self.resolve("beta").cpppath, [core, os.path.join(core, "extra")])

    def test_library_folders_that_exist(self):
        self.assertEqual(self.resolve().libpath, [self.path("lib")])

    def test_libraries_by_name_and_by_file(self):
        self.assertEqual(self.resolve().libs, ["m", "c", self.path("lib", "libfixture.a")])

    def test_the_linker_script_is_found_in_the_library_folders(self):
        self.assertEqual(self.resolve().ldscript, self.path("lib", "fixture.ld"))


class MissingLibraryTest(FixtureTest):
    missing = ("lib/libfixture.a",)

    def test_a_missing_library_file_fails(self):
        with self.assertRaises(rui3_recipe.RecipeError) as ctx:
            self.resolve()
        self.assertIn("library libfixture.a (-l:libfixture.a) not found in", str(ctx.exception))


class MissingLinkerScriptTest(FixtureTest):
    missing = ("lib/fixture.ld",)

    def test_a_missing_linker_script_fails(self):
        with self.assertRaises(rui3_recipe.RecipeError) as ctx:
            self.resolve()
        self.assertIn("linker script fixture.ld not found in", str(ctx.exception))


class MissingVariantTest(FixtureTest):
    missing = ("variants/alpha_variant/",)

    def test_a_missing_variant_folder_is_left_out(self):
        core = self.path("cores", "fixturecore")
        self.assertEqual(self.resolve().cpppath, [core, os.path.join(core, "extra")])


class ParsingTest(unittest.TestCase):
    def test_properties_skip_comments_and_blank_lines(self):
        self.assertEqual(rui3_recipe.parse_properties("# c\n\na=1\n b = x=y \nnot a property\n"),
                         [("a", "1"), ("b", "x=y")])

    def test_an_unbalanced_quote_fails(self):
        with self.assertRaises(rui3_recipe.RecipeError):
            rui3_recipe._tokenise("gcc '-DX=1")


if __name__ == "__main__":
    unittest.main()

"""
RUI3 framework build script, shared by every MCU family.

Projects select it with `framework = arduino`, because PlatformIO handles
Arduino libraries and sketches only for a framework of that name: it installs
the libraries an Arduino library depends on (every library.properties
"depends=" entry is marked as Arduino-only, and is skipped for any other
framework name, before this script runs), the library finder accepts Arduino
libraries, and .ino sketches are converted to C++ with generated prototypes.

Compiler and linker settings come from the BSP's own Arduino recipes
(platform.txt + boards.txt), resolved by builder/rui3_recipe.py for the
upstream board named in the board manifest (build.rui3.board). IDE menu
choices are set per project with board options, for example:

    board_build.rui3.supportcn470 = on
    board_build.rui3.debug = l2

Sources are laid out the way arduino-cli builds them: everything under
cores/<core> goes into a framework library, and the variant's files are
linked as objects, so they take precedence over default implementations in
the core (the nRF52 variant's app_error handlers, for instance).
"""

import os
import sys

from SCons.Script import COMMAND_LINE_TARGETS, DefaultEnvironment

Import("env")

platform = env.PioPlatform()
board = env.BoardConfig()

sys.path.insert(0, os.path.join(platform.get_dir(), "builder"))
import buildtime  # noqa: E402
import rui3_flags  # noqa: E402
import rui3_recipe  # noqa: E402


def fail(message):
    sys.stderr.write("Error: %s\n" % message)
    env.Exit(1)


core = board.get("build.core", "")
family = rui3_recipe.FAMILIES.get(core)
if not family:
    fail("unsupported RUI3 core '%s' (expected one of: %s)" % (
        core, ", ".join(sorted(rui3_recipe.FAMILIES))))

FRAMEWORK_DIR = platform.get_package_dir(family["package"])
if not FRAMEWORK_DIR or not os.path.isdir(FRAMEWORK_DIR):
    fail("%s is not installed" % family["package"])
CORE_DIR = os.path.join(FRAMEWORK_DIR, "cores", core)

upstream_board = board.get("build.rui3.board", "")
if not upstream_board:
    fail("board manifest has no build.rui3.board (the upstream boards.txt id)")

options = dict(board.get("build.rui3", {}))
options.pop("board", None)

toolchain_dir = platform.get_package_dir("toolchain-gccarmnoneeabi") or ""
try:
    bsp = rui3_recipe.Bsp(FRAMEWORK_DIR)
    cfg = bsp.resolve(
        upstream_board, options, arch=family["arch"],
        tool_paths={"arm-none-eabi-gcc": toolchain_dir})
except rui3_recipe.RecipeError as exc:
    fail(str(exc))

if options:
    print("RUI3 options: %s" % ", ".join(
        "%s=%s" % (menu, cfg.selections[menu])
        for menu in cfg.selections if menu.lower() in {k.lower() for k in options}))


def cppdefine(name, value):
    if value is None:
        return name
    # Recipe values such as "4.3.0" or "WisDuo RAK3172 Evaluation Board" keep
    # their quotes; StringifyMacro escapes them so they survive the shell.
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return (name, env.StringifyMacro(value[1:-1]))
    return (name, value)


def flags_build_dir():
    # The build folder as recipe flags name it: relative to the folder SCons
    # runs every command in (the project), as SCons already names the objects
    # and sources. On Windows the long commands go through response files,
    # which SCons writes in UTF-8 and GCC reads in the ANSI code page, so an
    # absolute path below a folder such as C:\Users\...\José broke the one
    # flag that held it (the map file's) and every link failed. A build folder
    # outside the project (build_dir) stays absolute.
    build_dir = env.subst("$BUILD_DIR")
    try:
        relative = os.path.relpath(build_dir, env.Dir("#").abspath)
    except ValueError:  # on another drive
        return build_dir
    if relative == os.pardir or relative.startswith(os.pardir + os.sep):
        return build_dir
    return relative


def single_arguments(flags):
    # The recipes name the build folder as $BUILD_DIR (the map file's
    # -Wl,-Map,$BUILD_DIR/${PROGNAME}.map). SCons splits a variable's value at
    # its spaces when it expands it inside a command, so a project folder with
    # a space in its path broke the flag into several arguments and the link
    # failed. Expanded here, each flag stays one argument, which SCons quotes.
    build_dir = flags_build_dir()
    return [env.subst(flag.replace("${BUILD_DIR}", build_dir).replace("$BUILD_DIR", build_dir), raw=1)
            if "$" in flag else flag for flag in flags]


# The recipes' extra flags hold defines whose names are not identifiers, such
# as -DRAK3372+RAK5005-O_V1.0: GCC defines RAK3372 with the rest as its body,
# and warns about the missing space in every C++ file. The BSP tests those
# macros, so they must stay exactly as they are; they go into a header
# instead, written with the space (the same macros, without the warning), and
# force-included (-include, read after every -D and -U) into every C, C++ and
# assembler file. The header hides no other warning. (The BSP headers' own
# macro redefinitions, which also warned in every file, are fixed in the BSP
# packages; see tools/bsp_patches.py.)
# Its path is relative to the project, like the build folder in the recipe
# flags (see flags_build_dir), except for the IDE's IntelliSense data (the
# idedata targets), which compiles nothing and gets the full path.
cmdline_defines, forced_defines = rui3_flags.split_defines(
    cfg.defines, [flag[2:] for flag in cfg.ccflags if flag.startswith("-U")])
if forced_defines:
    forced_header = os.path.join("FrameworkRUI3Defines", "rui3_defines.h")
    header_text = rui3_flags.forced_defines_header(forced_defines)
    header_path = os.path.join(env.subst("$BUILD_DIR"), forced_header)
    # SCons scans #include lines, not -include flags, so no object depends on
    # this header, and a change to it alone would rebuild nothing. Its text
    # follows the board's recipe flags, which change only with the board
    # (platformio.ini changes, and PlatformIO cleans the build folder) or
    # with the BSP's version (ARDUINO_BSP_VERSION on the command line changes,
    # and every file rebuilds). It is rewritten only when its text changes.
    old_text = None
    if os.path.isfile(header_path):
        with open(header_path) as f:
            old_text = f.read()
    if old_text != header_text:
        os.makedirs(os.path.dirname(header_path), exist_ok=True)
        with open(header_path, "w") as f:
            f.write(header_text)
    ide_data = bool({"idedata", "__idedata"} & set(COMMAND_LINE_TARGETS))
    header_dir = env.subst("$BUILD_DIR") if ide_data else flags_build_dir()
    env.Append(CPPFLAGS=["-include", os.path.join(header_dir, forced_header)])

env.Append(
    ASFLAGS=single_arguments(cfg.asflags),
    CCFLAGS=single_arguments(cfg.ccflags),
    CFLAGS=single_arguments(cfg.cflags),
    CXXFLAGS=single_arguments(cfg.cxxflags),
    CPPDEFINES=[cppdefine(name, value) for name, value in cmdline_defines],
    CPPPATH=cfg.cpppath,
    LINKFLAGS=single_arguments(cfg.linkflags),
    LIBPATH=cfg.libpath,
    # "-l:file.a" libraries are resolved to full paths; SCons would otherwise
    # strip the "lib" prefix and ".a" suffix and ask ld for the wrong name.
    LIBS=[env.File(lib) if os.path.isabs(lib) else lib for lib in cfg.libs],
)
# PlatformIO adds "-T $LDSCRIPT_PATH" itself; a -T in LINKFLAGS would be
# passed twice.
env.Replace(LDSCRIPT_PATH=cfg.ldscript)

# pio debug replaces the optimization and debug flags with debug_build_flags,
# by default -Og -g2 -ggdb2, which makes the code larger: the STM32WLE5
# firmware already fills about 90% of its flash. Debug builds keep the
# recipes' own flags instead (they already ask for debug information), unless
# the project sets debug_build_flags.
env.Replace(PIODEBUGFLAGS=[flag for flag in cfg.ccflags if flag.startswith(("-O", "-g"))])

# The RUI3 version of the BSP (platform.txt "version", e.g. 4.3.0 or
# RUI_5.0.2). The STM32 uploader refuses boards that run another major
# version (see builder/stm32_ymodem.py).
env.Replace(RUI3_VERSION=cfg.props.get("version", "").strip())

# nRF52 firmware is uploaded as a signed DFU package. Its settings (hardware
# and application version, SoftDevice id, signing key) are arguments of the
# nrfutil command in the BSP's zip recipe; builder/main.py builds the package.
if family["arch"] == "nrf52":
    import nrf52_dfu  # noqa: E402
    zip_recipe = bsp.recipe("recipe.objcopy.zip.pattern", cfg.props)
    if zip_recipe:
        try:
            env.Replace(RUI3_DFU=nrf52_dfu.package_options(zip_recipe))
        except nrf52_dfu.DfuError as exc:
            fail(str(exc))

    # The Arduino IDE also writes <name>_full.hex, the image an SWD probe can
    # write to an empty chip, with the post-objcopy hooks: nrfutil makes the
    # bootloader settings page, and mergehex merges it with the bootloader, the
    # SoftDevice and the application. builder/main.py writes the same files in
    # Python, from the options and prebuilt files those hooks name.
    import nrf52_full  # noqa: E402
    hook_prefix = "recipe.hooks.objcopy.postobjcopy."
    hook_keys = sorted(
        (key for key in cfg.props if key.startswith(hook_prefix) and key.endswith(".pattern")
         and key[len(hook_prefix):-len(".pattern")].isdigit()),
        key=lambda key: int(key[len(hook_prefix):-len(".pattern")]))
    if hook_keys:
        try:
            env.Replace(RUI3_FULL=nrf52_full.full_image_options(
                [bsp.recipe(key, cfg.props) for key in hook_keys],
                bsp.expand("{build.path}/{build.project_name}.hex", cfg.props),
                bsp.expand("{build.path}/{build.project_name}_full.hex", cfg.props)))
        except nrf52_full.FullHexError as exc:
            fail(str(exc))

# Apollo3 firmware is uploaded as an OTA package. The BSP's upload recipe
# names the file it sends; the objcopy recipe that builds that file with
# ota_binary_converter holds the package settings (load address, version).
# The other objcopy recipes build a package for Bluetooth OTA updates, which
# this platform does not build.
elif family["arch"] == "apollo3":
    import apollo3_ota  # noqa: E402
    upload_recipe = bsp.recipe(
        "tools.%s.upload.pattern" % cfg.props.get("upload.tool", ""), cfg.props)
    objcopy_recipes = [
        bsp.recipe(key, cfg.props) for key in sorted(cfg.props)
        if key.startswith("recipe.objcopy.") and key.endswith(".pattern")]
    try:
        env.Replace(RUI3_OTA=apollo3_ota.package_options(
            upload_recipe, objcopy_recipes,
            bsp.expand("{build.path}/{build.project_name}.bin", cfg.props)))
    except apollo3_ota.OtaError as exc:
        fail(str(exc))

# The BSP files a debug probe writes with the application and for the
# bootloader target (see builder/swd.py). A missing file only matters to those
# two, so it is kept as a message for them rather than failing every build.
import swd  # noqa: E402
if core in swd.FAMILIES:
    try:
        env.Replace(RUI3_SWD=swd.bsp_files(core, FRAMEWORK_DIR, cfg.props))
    except swd.SwdError as exc:
        env.Replace(RUI3_SWD={"error": str(exc)})

# BSP code embeds __FILE__ in assert and log messages, so the firmware would
# otherwise carry the absolute install path of the package: different on
# every machine, and on nRF52 about 2 KB more flash for a typical
# ~/.platformio path. Make those paths relative to the package root.
env.Append(CCFLAGS=["-fmacro-prefix-map=%s=." % FRAMEWORK_DIR])

# On Windows PlatformIO passes a command through a response file only when it
# is longer than 7,679 characters, and only there does it turn backslashes into
# forward slashes. nRF52 and Apollo3 commands are always longer; STM32WLE ones
# (about 7,500 characters on a CI runner) are not, so __FILE__ came out as
# src\main.cpp and .\cores\... there, and the image differed from the one
# built on Linux and macOS. A limit of 0 sends every compile, assemble and
# link through a response file. SCons computes a target's signature from the
# command before the response file is substituted, so nothing rebuilds.
if sys.platform == "win32":
    env.Replace(MAXLINELENGTH=0)

# The recipes compile with -w. Keep that for BSP sources only, so warnings in
# the project's own code are still reported.
framework_env = env.Clone()
framework_env.Append(CCFLAGS=cfg.warning_flags, ASFLAGS=cfg.warning_flags)

# arduino-cli compiles .c, .cpp and .S files. The STM32 BSP also carries a
# Tasking-compiler FreeRTOS port (port_asm.asm) that GCC cannot assemble.
# Lowercase .s is not filtered here: on Windows the glob would match .S too.
CORE_SRC_FILTER = "+<*> -<**/*.asm> -<**/*.ASM>"

# What PlatformIO compiles under CORE_SRC_FILTER: its source extensions but
# .asm. Compared in lower case, since only Windows uses it, where file names
# match without case.
COMPILED_EXTENSIONS = (".c", ".cc", ".cpp", ".cxx", ".c++", ".s", ".spp", ".sx")

IS_WINDOWS = sys.platform == "win32"


def shadowed_core_sources(core_dir, compiled=None):
    """Core sources the Arduino IDE compiles but never links.

    arduino-cli archives core objects into core.a under their file name
    (system_nrf52840.c.o) with `ar r`, which replaces a member of the same
    name. When two core sources share a file name, only the one archived last
    (in walk order, i.e. sorted by path) ends up in the firmware: on nRF52,
    the SDK's modules/nrfx/mdk/system_nrf52840.c replaces RUI3's own copy,
    which changes SystemInit() and the chip errata it applies at boot.
    Excluding the shadowed copies reproduces that.

    Given a list as compiled, the same walk also fills it with every source
    the build compiles from core_dir (relative paths), for the Windows path
    check.
    """
    by_name = {}
    for dirpath, dirnames, filenames in os.walk(core_dir):
        for name in filenames:
            if name.endswith((".c", ".cpp", ".S")):
                rel = os.path.relpath(os.path.join(dirpath, name), core_dir)
                by_name.setdefault(name, []).append(rel)
            if compiled is not None and os.path.splitext(name)[1].lower() in COMPILED_EXTENSIONS:
                compiled.append(os.path.relpath(os.path.join(dirpath, name), core_dir))
    shadowed = []
    for paths in by_name.values():
        paths.sort(key=lambda p: p.split(os.sep))
        shadowed.extend(paths[:-1])
    if compiled is not None:
        excluded = set(shadowed)
        compiled[:] = [path for path in compiled if path not in excluded]
    return sorted(shadowed)


compiled_core_sources = [] if IS_WINDOWS else None
core_filter = CORE_SRC_FILTER + "".join(
    " -<%s>" % path.replace(os.sep, "/")
    for path in shadowed_core_sources(CORE_DIR, compiled_core_sources))

# On Windows, the toolchain writes each core source's object file to
# $BUILD_DIR\FrameworkRUI3\<source>.o, and it cannot open any path over 259
# characters: ARM's GCC 9-2019-q4 executables carry no manifest declaring
# long-path support, so Windows keeps the limit for them even with long paths
# turned on. A deep project folder would make the build fail on one object,
# with an error about a file that cannot be found or created, so stop first
# and say what to change.
# (The variant's own objects, in FrameworkRUI3Variant, are a single folder
# deep and far shorter.) The IDE's IntelliSense data (the idedata targets)
# compiles nothing, so it is left to work.
if IS_WINDOWS and not {"idedata", "__idedata"} & set(COMMAND_LINE_TARGETS):
    import winpaths  # noqa: E402
    deepest_source, deepest_folder = winpaths.source_depths(compiled_core_sources)
    overrun = winpaths.object_path_overrun(
        env.subst("$BUILD_DIR"), deepest_source, deepest_folder)
    if overrun > 0:
        fail(winpaths.object_path_message(
            env.subst("$PROJECT_BUILD_DIR"), overrun,
            os.path.basename(env.subst("$PROJECT_DIR"))))

env.Prepend(LIBS=[
    framework_env.BuildLibrary(
        os.path.join("$BUILD_DIR", "FrameworkRUI3"), CORE_DIR, src_filter=core_filter)
])

variant_dir = cfg.props.get("build.variant.path", "")
if variant_dir and os.path.isdir(variant_dir):
    framework_env.BuildSources(
        os.path.join("$BUILD_DIR", "FrameworkRUI3Variant"), variant_dir,
        src_filter=CORE_SRC_FILTER + " -<version.c>")

    # The Arduino IDE stamps BUILD_DATE/BUILD_TIME into the variant's
    # version.c before every build (the firmware reports them over AT
    # commands). Do the same on a copy in the build folder rather than
    # editing the installed package.
    template = os.path.join(variant_dir, "version.c")
    if os.path.isfile(template):
        version_c = env.subst(os.path.join("$BUILD_DIR", "FrameworkRUI3Version", "version.c"))
        buildtime.generate_version_source(template, version_c)
        DefaultEnvironment().Append(PIOBUILDFILES=[
            framework_env.Object(os.path.splitext(version_c)[0] + ".o", version_c)
        ])

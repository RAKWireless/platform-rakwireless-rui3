"""
Compatibility patches applied to an upstream RUI3 BSP tree while it is being
repackaged as a PlatformIO framework package.

Every patch is a plain text substitution or a small added file, so it is safe
to run on any BSP version: if the original text is missing, either the patch is
already in place (the replacement text is present) or upstream changed the
file, in which case a warning is reported and the file is left as it was. The
one exception is the RAK5010's build flag (apply_board_flag_patches): without
it the board does not compile, so a boards.txt it cannot patch stops the
packaging instead.

Before the patches, folders the build never reads are removed (prune_unused),
when their paths are too deep to unpack on Windows.
"""

import glob
import os
import re
import shutil

# One line per patch for users, in the order apply_all() applies them. The
# release notes of every BSP release list these lines (tools/bsp.py notes), so
# a new or changed patch needs its line here too.
PATCH_NOTES = [
    ("STM32CubeWL `Projects/`", "ST's IDE example projects are left out of the STM32WLE package "
                                "(no sources, and nothing in the build uses them), so every path "
                                "is short enough to unpack on Windows; links to them in ST's "
                                "documentation inside the package no longer resolve."),
    ("FUOTA", "guards in the LoRaWAN FUOTA package sources, so they compile with the LoRaMac "
              "version the 4.x BSPs ship."),
    ("`app.h`", "the BSP headers reach the variant's own `app.h` even when the sketch has a "
                "file of that name."),
    ("Macro redefinitions", "an `#undef` before each place the BSP headers define a macro a "
                            "second time (`LED_BUILTIN`, `strncpy_P`, some variants' `PIN_SPI_*` "
                            "and `PIN_WIRE_*`, and a few others), so they no longer warn in every "
                            "file that includes them; every macro keeps the value it had."),
    ("RAK5010 `SOFT_SE`", "the RAK5010's build flags get the `-DSOFT_SE` every other nRF52 board "
                          "has; without it the LoRaMac-node sources, which RUI3 compiles for "
                          "every board, do not build, so the RAK5010 did not compile at all. "
                          "The flag adds no code to RAK5010 firmware."),
]

# The FUOTA package sources (LmhpFragmentation.c, LmhpClockSync.c,
# LmhpRemoteMcastSetup.c) still use the LmhPackage_t API of LoRaMac-node 4.4.7:
# an IsRunning member and an OnSendRequest callback. With LORA_STACK_104 defined
# (it is, for every 4.x board), LmhPackage_t uses IsTxPending and has no
# OnSendRequest, so these files stop compiling as soon as SUPPORT_FUOTA is
# enabled. The guards below let them compile with either API.
_ON_SEND_REQUEST_NULL = (
    "    .OnSendRequest = NULL,                                     // To be initialized by LmHandler\n"
    "    .OnDeviceTimeRequest = NULL,"
)
_ON_SEND_REQUEST_NULL_GUARDED = (
    "#ifndef LORA_STACK_104\n"
    "    .OnSendRequest = NULL,                                     // To be initialized by LmHandler\n"
    "#endif\n"
    "    .OnDeviceTimeRequest = NULL,"
)


def _is_running_guard(func):
    return (
        "    .IsRunning = %s," % func,
        "#ifdef LORA_STACK_104\n"
        "    .IsTxPending = %s,\n"
        "#else\n"
        "    .IsRunning = %s,\n"
        "#endif" % (func, func),
    )


def _send_guard(indent, prefix, package, payload):
    call = "%s%sPackage.OnSendRequest( &%s, LORAMAC_HANDLER_UNCONFIRMED_MSG );" % (
        indent + prefix, package, payload)
    return (
        call,
        "#ifdef LORA_STACK_104\n"
        "%sLmHandlerSend( &%s, LORAMAC_HANDLER_UNCONFIRMED_MSG );\n"
        "#else\n"
        "%s\n"
        "#endif" % (indent + prefix, payload, call),
    )


FUOTA_PATCHES = {
    "LmhpFragmentation.c": [
        _is_running_guard("LmhpFragmentationIsRunning"),
        (_ON_SEND_REQUEST_NULL, _ON_SEND_REQUEST_NULL_GUARDED),
        _send_guard("            ", "", "LmhpFragmentation", "cmdReplyAppData"),
    ],
    "LmhpClockSync.c": [
        _is_running_guard("LmhpClockSyncIsRunning"),
        (_ON_SEND_REQUEST_NULL, _ON_SEND_REQUEST_NULL_GUARDED),
        _send_guard("        ", "", "LmhpClockSync", "appData"),
        _send_guard("    ", "return ", "LmhpClockSync", "appData"),
    ],
    "LmhpRemoteMcastSetup.c": [
        _is_running_guard("LmhpRemoteMcastSetupIsRunning"),
        (_ON_SEND_REQUEST_NULL, _ON_SEND_REQUEST_NULL_GUARDED),
        _send_guard("        ", "", "LmhpRemoteMcastSetup", "appData"),
    ],
}


# ruiTop.h, which Arduino.h includes, reaches the variant's app.h (prototypes of
# rui_setup, rui_loop and app_cli_handler) with #include "app.h". arduino-cli
# never puts the sketch folder on the include path, so that always finds
# variants/<variant>/app.h. PlatformIO puts the project's src/ and include/
# folders on it, and many RUI3 sketches have an app.h of their own: it would be
# included in the middle of the BSP headers, before the Arduino classes it uses
# are declared, and the build fails in unrelated places (in RAK's
# RUI3-Best-Practice examples: "'::Print' has not been declared" in ArduinoJson,
# redefined structs). No include-path order fixes it for both the BSP and the
# sketch, because the BSP reaches the variant folder only through -I. So
# ruiTop.h includes a header that exists only in the variant folders, and that
# header includes the app.h next to it: a quoted include is looked up in the
# including file's own folder first.
VARIANT_APP_HEADER = "rui3_variant_app.h"
_RUITOP_PATCH = ('#include "app.h"\n', '#include "%s"\n' % VARIANT_APP_HEADER)
_VARIANT_APP_SOURCE = (
    "/*\n"
    " * Added when this BSP was repackaged for PlatformIO. ruiTop.h includes this\n"
    " * file instead of \"app.h\": PlatformIO puts the project's src/ and include/\n"
    " * folders on the include path, so a sketch's own app.h would be found\n"
    " * instead of this variant's. A quoted include is looked up next to the\n"
    " * including file first, so the line below reaches the app.h in this folder.\n"
    " */\n"
    "#include \"app.h\"\n"
)


def _patch_file(bsp_root, path, patches, log):
    """Apply (old, new) text substitutions to one file; True if it changed."""
    rel = os.path.relpath(path, bsp_root)
    if not os.path.isfile(path):
        log("  warning: patch target not found: %s" % rel)
        return False
    with open(path, "r", newline="") as f:
        original = f.read()
    # The STM32 BSP uses CRLF line endings and the others use LF. Matching on
    # LF-normalised text keeps a single set of patch strings for all three.
    content = original.replace("\r\n", "\n")
    for old, new in patches:
        # A replacement may still contain the original text (the FUOTA guards
        # keep it inside #else), so look for the replacement first; otherwise a
        # second run would nest the guards.
        if new in content:
            continue
        if old in content:
            content = content.replace(old, new)
        else:
            log("  warning: %s: text to patch not found: %r" % (rel, old[:70]))
    if content == original.replace("\r\n", "\n"):
        return False
    with open(path, "w", newline="\n") as f:
        f.write(content)
    return True


def apply_fuota_patches(bsp_root, core_dir, log=print):
    """Patch the FUOTA package sources under cores/<core_dir>/.../lora/packages.

    Returns the list of files that were modified.
    """
    packages_dir = os.path.join(
        bsp_root, "cores", core_dir, "component", "service", "lora", "packages"
    )
    changed = []
    for filename, patches in FUOTA_PATCHES.items():
        path = os.path.join(packages_dir, filename)
        if _patch_file(bsp_root, path, patches, log):
            changed.append(os.path.relpath(path, bsp_root))
    return changed


def apply_variant_app_patch(bsp_root, core_dir, log=print):
    """Make ruiTop.h reach the variant's app.h even when the sketch has one.

    Returns the list of files that were modified or added.
    """
    changed = []
    variants_dir = os.path.join(bsp_root, "variants")
    variants = sorted(os.listdir(variants_dir)) if os.path.isdir(variants_dir) else []
    if not variants:
        log("  warning: no variants in %s" % os.path.relpath(variants_dir, bsp_root))
        return changed
    for variant in variants:
        folder = os.path.join(variants_dir, variant)
        if not os.path.isdir(folder):
            continue
        if not os.path.isfile(os.path.join(folder, "app.h")):
            # ruiTop.h needs an app.h from the variant; without one, the
            # Arduino IDE would fail on this variant too.
            log("  warning: variant %s has no app.h" % variant)
            continue
        path = os.path.join(folder, VARIANT_APP_HEADER)
        if os.path.isfile(path):
            with open(path, "r", newline="") as f:
                if f.read() == _VARIANT_APP_SOURCE:
                    continue
        with open(path, "w", newline="\n") as f:
            f.write(_VARIANT_APP_SOURCE)
        changed.append(os.path.relpath(path, bsp_root))

    ruitop = os.path.join(bsp_root, "cores", core_dir, "component", "rui_v3_api", "ruiTop.h")
    if _patch_file(bsp_root, ruitop, [_RUITOP_PATCH], log):
        changed.append(os.path.relpath(ruitop, bsp_root))
    return changed


# ST's STM32CubeWL package keeps its example projects for the NUCLEO-WL55JC
# board in Projects/: IAR, Keil and STM32CubeIDE project files, CubeMX .ioc
# files, linker scripts and the examples' headers, about 5,400 files and 44 MB,
# with no C sources. No recipe, include path or source refers to the folder, so
# the build never reads it, but it holds the deepest paths of any BSP package:
# up to 182 characters below the package root, against 137 for the deepest
# file left in the STM32WLE package without it. PlatformIO unpacks a package
# 36 characters below its core folder, and with long paths turned off (the
# Windows default) no path may exceed 259 characters, so those files alone
# limited the core folder, normally C:\Users\<user>\.platformio, to 41
# characters.
PRUNED_FOLDERS = {
    "STM32WLE": [os.path.join("cores", "STM32WLE", "external", "STM32CubeWL", "Projects")],
}


def prune_unused(bsp_root, core_dir, log=print):
    """Remove the folders of PRUNED_FOLDERS for this core.

    Returns the removed folders, relative to bsp_root. A folder that is
    already gone is reported, since upstream may have moved it.
    """
    removed = []
    for rel in PRUNED_FOLDERS.get(core_dir, []):
        path = os.path.join(bsp_root, rel)
        if not os.path.isdir(path):
            log("  warning: folder to prune not found: %s" % rel)
            continue
        count = sum(len(files) for _, _, files in os.walk(path))
        shutil.rmtree(path)
        log("  removed %s (%d files)" % (rel, count))
        removed.append(rel)
    return removed


# Some BSP headers define a macro that another BSP header has already defined,
# with a different body: ruiTop.h's LED_BUILTIN after the variant's, WString.h's
# strncpy_P, and so on. GCC warns "X redefined" at the second definition in
# every file that includes it, so every project and library file got the same
# warnings (116 on RAK's EPD-2.13 example for a RAK3172, 6 of them the
# project's own), which buried the ones that matter. GCC replaces a redefined
# macro with its new body, so an #undef just before the second definition
# leaves every macro as it was and only removes the warning. The list holds
# exactly the definitions that warned when Arduino.h, Wire.h, SPI.h and
# Stream.h were compiled for every board of the 4.3.0 BSPs: any other warning
# from the BSP headers still shows, and one that a later BSP adds shows up
# instead of being hidden.
REDEFINED_MACROS = {
    "STM32WLE": [
        ("cores/STM32WLE/component/rui_v3_api/WString.h", ["strncpy_P"]),
        ("cores/STM32WLE/component/rui_v3_api/ruiTop.h", ["LED_BUILTIN"]),
        ("variants/*/variant.h", ["NUM_ANALOG_INPUTS", "PIN_SPI_MISO", "PIN_SPI_MOSI",
                                  "PIN_SPI_SCK", "PIN_WIRE_SDA", "PIN_WIRE_SCL"]),
    ],
    "nRF5": [
        ("cores/nRF5/component/rui_v3_api/WString.h", ["strncpy_P"]),
        ("cores/nRF5/component/rui_v3_api/ruiTop.h", ["LED_BUILTIN"]),
        ("cores/nRF5/component/service/mode/cli/atcmd_queue.h", ["CONCAT_2", "STRINGIFY_", "STRINGIFY"]),
    ],
    "apollo3": [
        ("cores/apollo3/component/rui_v3_api/WString.h", ["strncpy_P"]),
        ("cores/apollo3/component/rui_v3_api/ruiTop.h", ["LED_BUILTIN"]),
        ("variants/*/pin_define.h", ["digitalPinToPinName"]),
    ],
}

_DEFINE = re.compile(r"[ \t]*#[ \t]*define[ \t]+([A-Za-z_][A-Za-z0-9_]*)")


def _undef_before_defines(path, macros):
    """Put "#undef NAME" on the line before each "#define NAME" of the given
    macros, with that line's ending. Returns (changed, missing names). Read
    and written as Latin-1, which keeps every byte as it was."""
    with open(path, "r", encoding="latin-1", newline="") as f:
        lines = f.read().splitlines(keepends=True)
    out, found, changed = [], set(), False
    for line in lines:
        match = _DEFINE.match(line)
        if match and match.group(1) in macros:
            name = match.group(1)
            found.add(name)
            undef = "#undef %s" % name
            # Already patched: a second run changes nothing.
            if not (out and out[-1].strip() == undef):
                indent = line[:len(line) - len(line.lstrip(" \t"))]
                eol = line[len(line.rstrip("\r\n")):] or "\n"
                out.append(indent + undef + eol)
                changed = True
        out.append(line)
    if changed:
        with open(path, "w", encoding="latin-1", newline="") as f:
            f.write("".join(out))
    return changed, [name for name in macros if name not in found]


def apply_redefinition_patches(bsp_root, core_dir, log=print):
    """Put an #undef before each definition of REDEFINED_MACROS for this core.

    Returns the list of files that were modified.
    """
    changed = []
    for pattern, macros in REDEFINED_MACROS.get(core_dir, []):
        paths = sorted(glob.glob(os.path.join(bsp_root, *pattern.split("/"))))
        if not paths:
            log("  warning: patch target not found: %s" % pattern)
            continue
        for path in paths:
            rel = os.path.relpath(path, bsp_root)
            modified, missing = _undef_before_defines(path, macros)
            for name in missing:
                log("  warning: %s: no #define %s to patch" % (rel, name))
            if modified:
                changed.append(rel)
    return changed


# RUI3 compiles the LoRaMac-node sources for every nRF52 board, the boards
# without LoRa included, and those sources need SOFT_SE: NUM_OF_KEYS and the
# KeyList member of SecureElementNvmData_t exist only with it
# (secure-element-nvm.h). Every nRF52 board in boards.txt passes -DSOFT_SE
# except the RAK5010, so that board does not compile on the 4.2.3 and 4.3.0
# BSPs, in the Arduino IDE either. Guarding the code that fails is not
# enough: soft-se.c and se-identity.h then fail the same way. The flag adds no
# code to RAK5010 firmware: built with the 4.3.0 BSP, it changes the
# preprocessed text of only the LoRaMac-node sources and NvmDataMgmt.c, and
# none of those is linked into an image for this board, which has no LoRa
# radio and so never calls them (checked on an empty sketch and RAK's seven
# RAK5010 examples, with the linker map and the symbol table).
#
# This is the only build setting the packages add to upstream's. A boards.txt
# without exactly one feature line for the board stops the packaging, so no
# package ships without the flag; once upstream passes the flag itself, the
# patch changes nothing and says it can be removed.
BOARD_FLAG_PATCHES = {
    "nRF5": [("WisTrioRAK5010Board", "-DSOFT_SE")],
}


def _flags(line):
    """The flags of a boards.txt line, the part after its "=", as tokens."""
    return line.split(b"=", 1)[1].split() if b"=" in line else []


def apply_board_flag_patches(bsp_root, core_dir, log=print):
    """Append the flags of BOARD_FLAG_PATCHES to their boards'
    build.flags.feature lines in boards.txt.

    Returns the list of files that were modified. Raises SystemExit when a
    board's feature line is missing or repeated, or boards.txt is missing.
    """
    patches = BOARD_FLAG_PATCHES.get(core_dir, [])
    if not patches:
        return []
    path = os.path.join(bsp_root, "boards.txt")
    if not os.path.isfile(path):
        raise SystemExit("error: the %s BSP has no boards.txt to add %s to"
                         % (core_dir, ", ".join(flag for _, flag in patches)))
    # Bytes, so every other line and every line ending stay as they were.
    with open(path, "rb") as f:
        lines = f.read().splitlines(keepends=True)
    changed = False
    for board, flag in patches:
        prefix, token = (board + ".").encode(), flag.encode()
        if any(line.startswith(prefix) and token in _flags(line) for line in lines):
            log("  warning: boards.txt already passes %s for %s; remove this patch when "
                "pinning this tag" % (flag, board))
            continue
        feature = (board + ".build.flags.feature=").encode()
        found = [i for i, line in enumerate(lines) if line.startswith(feature)]
        if len(found) != 1:
            raise SystemExit("error: boards.txt has %d %s lines, not one; cannot add %s"
                             % (len(found), feature.decode(), flag))
        line = lines[found[0]]
        text = line.rstrip(b"\r\n")
        lines[found[0]] = text + b" " + token + line[len(text):]
        changed = True
    if not changed:
        return []
    with open(path, "wb") as f:
        f.write(b"".join(lines))
    return [os.path.relpath(path, bsp_root)]


def apply_all(bsp_root, core_dir, log=print):
    """Prune unused folders, then apply every compatibility patch.

    Returns the modified files; the pruned folders are logged as they go.
    """
    prune_unused(bsp_root, core_dir, log=log)
    return (apply_fuota_patches(bsp_root, core_dir, log=log)
            + apply_variant_app_patch(bsp_root, core_dir, log=log)
            + apply_redefinition_patches(bsp_root, core_dir, log=log)
            + apply_board_flag_patches(bsp_root, core_dir, log=log))

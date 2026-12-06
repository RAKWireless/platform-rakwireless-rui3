"""
The merged nRF52 image (`<name>_full.hex`) and its bootloader settings page, in
pure Python.

After each build the Arduino IDE runs three post-objcopy hooks from the BSP's
platform.txt:

1. `nrfutil settings generate`: the bootloader settings page for the new
   application (its size and CRC, marked valid), so that the bootloader starts
   it instead of waiting for an update;
2. `mergehex`: the settings and the board's bootloader;
3. `mergehex`: that, the SoftDevice and the application, giving `_full.hex`,
   which an SWD probe can write to an empty chip.

full_image_options() reads those hooks, so the options and the prebuilt files
come from the BSP; an option or a step this module does not implement is an
error, so that an upstream change is noticed instead of silently giving another
image. make_settings() and make_full() then write the same bytes at the same
addresses as nrfutil 6.1.7 and mergehex 10.15.4.

    python nrf52_full.py settings --start-address 0xFF000 --application-version 1 \\
        --bootloader-version 3 app.hex settings.hex
"""

import argparse
import os
import struct
import sys
import zlib

import nrf52_dfu


class FullHexError(Exception):
    pass


# ---------------------------------------------------------------------------
# Bootloader settings page
# ---------------------------------------------------------------------------

FAMILY = "NRF52840"
PAGE_SIZE = 0x1000  # nRF52840 flash page

# Settings format 1 of the nRF5 SDK bootloader, as nrfutil 6.1.7 writes it:
# a CRC32 of the rest, then settings version, application version, bootloader
# version, bank layout, current bank, bank 0 (image size, image CRC, bank code),
# and fourteen words left at zero (bank 1, write offset, SoftDevice size and
# the progress fields). 0x5C bytes in all.
SETTINGS_WORDS = 23
BANK_VALID_APP = 1

# nrfutil writes a copy of the page one flash page lower: bootloaders from
# nRF5 SDK 15.1 on restore the settings from it if the page is damaged.
BACKUP_OFFSET = PAGE_SIZE


def settings_page(app_hex, start_address, app_version, bl_version, settings_version=1):
    """Records [(address, bytes)] of the settings page for app_hex, and its
    backup, as `nrfutil settings generate` writes them."""
    if settings_version != 1:
        raise FullHexError("bootloader settings version %d is not implemented "
                           "(only version 1)" % settings_version)
    try:
        # The image nrfutil reads: lowest to highest address, gaps filled with
        # 0xFF, the length rounded up to a whole word. Its size and CRC are
        # what the bootloader checks before starting the application.
        image = nrf52_dfu.application_image(app_hex)
    except nrf52_dfu.DfuError as exc:
        raise FullHexError(str(exc))
    words = [0] * SETTINGS_WORDS
    words[1:9] = [settings_version, app_version, bl_version, 0, 0,
                  len(image), zlib.crc32(image) & 0xFFFFFFFF, BANK_VALID_APP]
    body = struct.pack("<%dI" % (SETTINGS_WORDS - 1), *words[1:])
    page = struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF) + body
    return [(start_address - BACKUP_OFFSET, page), (start_address, page)]


# ---------------------------------------------------------------------------
# Intel HEX: merge and write
# ---------------------------------------------------------------------------

def read_records(path):
    try:
        return nrf52_dfu.read_hex(path)
    except nrf52_dfu.DfuError as exc:
        raise FullHexError(str(exc))
    except OSError as exc:
        raise FullHexError("cannot read %s: %s" % (path, exc.strerror or exc))


def merge(parts):
    """Merge [(name, records)] into one sorted list of records.

    Like mergehex, any two parts that cover the same address are an error,
    even with the same bytes there: the parts of a full image never overlap,
    so an overlap means a file is not what it should be.
    """
    owner = {}
    merged = []
    for name, records in parts:
        for address, data in records:
            for offset in range(len(data)):
                other = owner.setdefault(address + offset, name)
                if other != name:
                    raise FullHexError("%s and %s both hold data at 0x%08X"
                                       % (other, name, address + offset))
            merged.append((address, data))
    merged.sort(key=lambda record: record[0])
    return merged


def _record(address, rtype, data):
    raw = bytearray([len(data), (address >> 8) & 0xFF, address & 0xFF, rtype]) + data
    raw.append(-sum(raw) & 0xFF)
    return ":" + "".join("%02X" % b for b in raw)


def hex_lines(records):
    """Intel HEX lines for records: 16-byte data records that never cross a
    16-byte boundary, an extended linear address record wherever the upper
    16 bits change, and the end-of-file record."""
    memory = {}
    for address, data in records:
        for offset, value in enumerate(data):
            memory[address + offset] = value
    lines = []
    upper = None
    addresses = sorted(memory)
    i = 0
    while i < len(addresses):
        start = addresses[i]
        end = start
        while (end + 1 in memory and (end + 1) % 16 and end + 1 - start < 16):
            end += 1
        if start >> 16 != upper:
            upper = start >> 16
            lines.append(_record(0, 0x04, bytes(bytearray([upper >> 8, upper & 0xFF]))))
        data = bytes(bytearray(memory[a] for a in range(start, end + 1)))
        lines.append(_record(start & 0xFFFF, 0x00, data))
        i += end - start + 1
    lines.append(":00000001FF")
    return lines


def write_hex(path, records, eol):
    with open(path, "w", newline="") as f:
        f.write(eol.join(hex_lines(records)) + eol)


# ---------------------------------------------------------------------------
# The BSP's post-objcopy hooks
# ---------------------------------------------------------------------------

APP = "application"
SETTINGS = "settings"


def _program(args):
    """Tool name of a hook command, without its folder or .exe."""
    name = os.path.basename(args[0].replace("\\", "/")) if args else ""
    return name[:-4] if name.lower().endswith(".exe") else name


def settings_options(args):
    """Options of an `nrfutil settings generate` command, and its output file.

    RUI3 BSPs keep the command in platform.txt; reading it from there keeps the
    page identical to the Arduino IDE's. An option this module does not
    implement is an error.
    """
    if _program(args) != "nrfutil" or args[1:3] != ["settings", "generate"]:
        raise FullHexError("not an `nrfutil settings generate` command: %s" % " ".join(args))
    options = {"family": None, "start_address": None, "app_version": None,
               "bl_version": None, "settings_version": None, "application": None}
    with_value = {
        "--family": ("family", str),
        "--start-address": ("start_address", lambda v: int(v, 0)),
        "--application": ("application", str),
        "--application-version": ("app_version", lambda v: int(v, 0)),
        "--bootloader-version": ("bl_version", lambda v: int(v, 0)),
        "--bl-settings-version": ("settings_version", lambda v: int(v, 0)),
    }
    output = None
    rest = args[3:]
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg in with_value and i + 1 < len(rest):
            name, convert = with_value[arg]
            try:
                options[name] = convert(rest[i + 1])
            except ValueError:
                raise FullHexError("invalid value %r for %s in the BSP's settings recipe"
                                   % (rest[i + 1], arg))
            i += 2
        elif not arg.startswith("-") and output is None:
            output = arg
            i += 1
        else:
            raise FullHexError("the BSP's settings recipe uses `%s`, which this platform "
                               "does not implement yet" % arg)
    missing = sorted(k for k, v in options.items() if v is None)
    if missing or output is None:
        raise FullHexError("the BSP's settings recipe sets no %s"
                           % ", ".join(missing + ([] if output else ["output file"])))
    if options["family"] != FAMILY:
        raise FullHexError("the BSP's settings recipe is for %s; only %s is implemented"
                           % (options["family"], FAMILY))
    if options["settings_version"] != 1:
        raise FullHexError("the BSP's settings recipe asks for settings version %d; "
                           "only version 1 is implemented" % options["settings_version"])
    del options["family"]
    return options, output


def merge_inputs(args):
    """Input files and output file of a `mergehex -m <files> -o <file>` command."""
    if _program(args) != "mergehex":
        raise FullHexError("not a `mergehex` command: %s" % " ".join(args))
    inputs, output = [], None
    i = 1
    while i < len(args):
        if args[i] in ("-m", "--merge"):
            i += 1
            while i < len(args) and not args[i].startswith("-"):
                inputs.append(args[i])
                i += 1
        elif args[i] in ("-o", "--output") and i + 1 < len(args) and output is None:
            output = args[i + 1]
            i += 2
        else:
            raise FullHexError("the BSP's merge recipe uses `%s`, which this platform "
                               "does not implement yet" % args[i])
    if not inputs or output is None:
        raise FullHexError("not a complete `mergehex -m <files> -o <file>` command: %s"
                           % " ".join(args))
    return inputs, output


def full_image_options(hooks, app_hex, full_hex):
    """Settings options and parts of the full image, from the hooks.

    hooks are the post-objcopy hook commands in the order they run, each a
    list of arguments; app_hex and full_hex are the names they give the
    application and the merged image. Files one hook writes and a later one
    reads are followed, so the result does not depend on how upstream splits
    the merge: parts lists APP, SETTINGS and the BSP's own files, in the order
    the hooks merge them.
    """
    produced = {}
    settings = None
    for args in hooks:
        program = _program(args)
        if program == "nrfutil":
            options, output = settings_options(args)
            if options.pop("application") != app_hex:
                raise FullHexError("the BSP's settings recipe reads %s, not the "
                                   "application %s" % (" ".join(args), app_hex))
            if settings is not None:
                raise FullHexError("the BSP's hooks generate the settings page twice")
            settings = options
            produced[output] = [SETTINGS]
        elif program == "mergehex":
            inputs, output = merge_inputs(args)
            parts = []
            for name in inputs:
                if name in produced:
                    parts.extend(produced[name])
                elif name == app_hex:
                    parts.append(APP)
                else:
                    parts.append(name)
            produced[output] = parts
        else:
            raise FullHexError("the BSP's post-objcopy hooks run `%s`, which this "
                               "platform does not implement" % (program or " ".join(args)))
    if full_hex not in produced:
        raise FullHexError("the BSP's post-objcopy hooks do not write %s" % full_hex)
    parts = produced[full_hex]
    if settings is None or SETTINGS not in parts or APP not in parts:
        raise FullHexError("the BSP's post-objcopy hooks do not merge the application "
                           "with its settings page")
    return {"settings": settings, "parts": parts}


# Line endings as the two tools write them on every host, so that both files
# are byte-identical to the Arduino IDE's: nrfutil writes LF, mergehex CRLF.
SETTINGS_EOL = "\n"
FULL_EOL = "\r\n"


def make_settings(app_hex, out_path, settings):
    write_hex(out_path, settings_page(app_hex, **settings), SETTINGS_EOL)


def make_full(app_hex, out_path, settings, parts):
    named = []
    for part in parts:
        if part == APP:
            named.append((app_hex, read_records(app_hex)))
        elif part == SETTINGS:
            named.append(("the settings page", settings_page(app_hex, **settings)))
        else:
            named.append((part, read_records(part)))
    write_hex(out_path, merge(named), FULL_EOL)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command")
    p = sub.add_parser("settings", help="write the bootloader settings page for an application")
    p.add_argument("--start-address", type=lambda v: int(v, 0), default=0xFF000)
    p.add_argument("--application-version", type=lambda v: int(v, 0), default=1)
    p.add_argument("--bootloader-version", type=lambda v: int(v, 0), required=True)
    p.add_argument("app_hex")
    p.add_argument("out_hex")
    args = parser.parse_args(argv)
    if args.command != "settings":
        parser.print_help()
        return 2
    try:
        make_settings(args.app_hex, args.out_hex, {
            "start_address": args.start_address, "app_version": args.application_version,
            "bl_version": args.bootloader_version, "settings_version": 1})
    except FullHexError as exc:
        sys.stderr.write("Error: %s\n" % exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

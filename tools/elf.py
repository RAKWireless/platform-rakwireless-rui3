"""
Read the sections and symbols of a 32-bit little-endian ELF file, the format of
every RUI3 firmware image, in pure Python.

tools/parity.py compares the images that arduino-cli and PlatformIO build with
it. The allocated sections (what ends up in flash or RAM) decide whether two
images are the same; the symbols only say where they differ, since several
names can cover one range, and some have no bytes at all.

    elf = read_elf("firmware.elf")
    for section in elf.alloc_sections():
        print(section.name, hex(section.addr), section.size)
"""

import struct

SHF_ALLOC = 0x2

SHT_SYMTAB = 2
SHT_RELA = 4
SHT_NOBITS = 8
SHT_REL = 9

SHN_UNDEF = 0
SHN_LORESERVE = 0xFF00
SHN_ABS = 0xFFF1
SHN_COMMON = 0xFFF2

STT_NOTYPE = 0
STT_OBJECT = 1
STT_FUNC = 2
STT_SECTION = 3
STT_FILE = 4

EM_ARM = 40

SYMBOL_TYPES = {STT_NOTYPE: "NOTYPE", STT_OBJECT: "OBJECT", STT_FUNC: "FUNC",
                STT_SECTION: "SECTION", STT_FILE: "FILE"}


class ElfError(Exception):
    pass


class Section(object):
    def __init__(self, index, name, sh_type, flags, addr, offset, size, link, data, info=0):
        self.index = index
        self.name = name
        self.type = sh_type
        self.flags = flags
        self.addr = addr
        self.offset = offset
        self.size = size
        self.link = link
        # For a relocation section, the index of the section it patches.
        self.info = info
        # NOBITS sections (.bss) take memory but have no bytes in the file.
        self.data = data

    @property
    def alloc(self):
        return bool(self.flags & SHF_ALLOC)

    @property
    def nobits(self):
        return self.type == SHT_NOBITS

    def __repr__(self):
        return "Section(%r, addr=0x%x, size=%d)" % (self.name, self.addr, self.size)


class Symbol(object):
    def __init__(self, name, value, size, sym_type, bind, shndx, thumb):
        self.name = name
        self.value = value
        self.size = size
        self.type = sym_type
        self.bind = bind
        self.shndx = shndx
        self.thumb = thumb

    @property
    def address(self):
        # On ARM, bit 0 of a function symbol's value marks Thumb code; the
        # code itself starts at the even address.
        return self.value & ~1 if self.thumb else self.value

    @property
    def type_name(self):
        return SYMBOL_TYPES.get(self.type, str(self.type))

    def __repr__(self):
        return "Symbol(%r, 0x%x, size=%d, %s)" % (self.name, self.value, self.size, self.type_name)


class Elf(object):
    """An ELF file: .sections (every section header, in order) and .symbols
    (the .symtab entries, without the null entry; None when the file has no
    .symtab, as in a stripped image)."""

    def __init__(self, sections, symbols, machine):
        self.sections = sections
        self.symbols = symbols
        self.machine = machine

    def section(self, name):
        for section in self.sections:
            if section.name == name:
                return section
        return None

    def alloc_sections(self):
        """The sections loaded into flash or RAM, with a size: what the firmware
        is. Debug and other unallocated sections are left out."""
        return [s for s in self.sections if s.alloc and s.size]

    def symbol_bytes(self, symbol):
        """The bytes a symbol covers in the image, or None when it has none to
        compare:
        - undefined, absolute and common symbols have no section;
        - a zero-size symbol covers nothing;
        - a symbol in a NOBITS section (.bss) or an unallocated one (debug)
          has no bytes in the image.
        A Thumb function's bytes start at its address with bit 0 cleared.
        Several names for one range (aliases) give the same bytes.
        """
        if symbol.shndx in (SHN_UNDEF, SHN_ABS, SHN_COMMON) or symbol.shndx >= SHN_LORESERVE:
            return None
        if not symbol.size or symbol.shndx >= len(self.sections):
            return None
        section = self.sections[symbol.shndx]
        if not section.alloc or section.nobits:
            return None
        start = symbol.address - section.addr
        end = start + symbol.size
        if start < 0 or end > len(section.data):
            return None
        return section.data[start:end]

    def relocations(self):
        """The relocations that patch allocated sections (an object file's
        code and data), as (section, offset, type, target, addend):
        - section is the name of the section patched;
        - target is the symbol's name, or the section's name for a section
          symbol, so two objects compare by what they point at, whatever the
          order of their symbol tables;
        - addend is None for REL entries, whose addend is in the patched bytes.
        Relocations of debug sections are left out."""
        out = []
        for section in self.sections:
            if section.type not in (SHT_REL, SHT_RELA) or self.symbols is None:
                continue
            if section.info >= len(self.sections) or not self.sections[section.info].alloc:
                continue
            patched = self.sections[section.info].name
            size = 12 if section.type == SHT_RELA else 8
            for pos in range(0, len(section.data) - size + 1, size):
                if section.type == SHT_RELA:
                    offset, info, addend = struct.unpack_from("<IIi", section.data, pos)
                else:
                    (offset, info), addend = struct.unpack_from("<II", section.data, pos), None
                index, rtype = info >> 8, info & 0xFF
                target = None
                if 0 < index <= len(self.symbols):
                    symbol = self.symbols[index - 1]
                    if symbol.type == STT_SECTION and symbol.shndx < len(self.sections):
                        target = self.sections[symbol.shndx].name
                    else:
                        target = symbol.name
                out.append((patched, offset, rtype, target, addend))
        return out


def _string(table, offset):
    end = table.find(b"\0", offset)
    return table[offset:end if end >= 0 else len(table)].decode("utf-8", "replace")


def parse_elf(data):
    """Parse ELF32 little-endian bytes into an Elf."""
    if len(data) < 52 or data[:4] != b"\x7fELF":
        raise ElfError("not an ELF file")
    if data[4] != 1:
        raise ElfError("not a 32-bit ELF file")
    if data[5] != 1:
        raise ElfError("not a little-endian ELF file")
    (machine,) = struct.unpack_from("<H", data, 18)
    shoff, = struct.unpack_from("<I", data, 32)
    shentsize, shnum, shstrndx = struct.unpack_from("<HHH", data, 46)
    if shoff == 0 or shnum == 0:
        raise ElfError("the file has no section headers")
    if shentsize < 40 or shoff + shnum * shentsize > len(data):
        raise ElfError("truncated section headers")

    headers = []
    for i in range(shnum):
        headers.append(struct.unpack_from("<IIIIIIIIII", data, shoff + i * shentsize))
    if shstrndx >= shnum:
        raise ElfError("bad section name table index")
    names_hdr = headers[shstrndx]
    names = data[names_hdr[4]:names_hdr[4] + names_hdr[5]]

    sections = []
    for i, (name, sh_type, flags, addr, offset, size, link, info, _, _) in enumerate(headers):
        if sh_type == SHT_NOBITS or i == 0:
            content = b""
        else:
            if offset + size > len(data):
                raise ElfError("section %d runs past the end of the file" % i)
            content = data[offset:offset + size]
        sections.append(Section(i, _string(names, name), sh_type, flags, addr, offset,
                                size, link, content, info))

    symbols = None
    symtab = next((s for s in sections if s.type == SHT_SYMTAB), None)
    if symtab is not None:
        strtab = sections[symtab.link].data if symtab.link < len(sections) else b""
        entsize = headers[symtab.index][9] or 16
        symbols = []
        for i in range(1, len(symtab.data) // entsize):
            st_name, value, size, info, _, shndx = struct.unpack_from(
                "<IIIBBH", symtab.data, i * entsize)
            sym_type = info & 0xF
            symbols.append(Symbol(_string(strtab, st_name), value, size, sym_type, info >> 4,
                                  shndx, machine == EM_ARM and sym_type == STT_FUNC
                                  and bool(value & 1)))
    return Elf(sections, symbols, machine)


def read_elf(path):
    with open(path, "rb") as f:
        return parse_elf(f.read())

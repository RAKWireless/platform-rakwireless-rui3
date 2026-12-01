#!/usr/bin/env python3
"""
Compare the firmware images CI builds on each runner.

With SOURCE_DATE_EPOCH set, the same commit should give the same images on
every OS. This reports where it does not, and helps tell path strings (a
build folder or a __FILE__ that differs between hosts) from a real code
difference.

  collect   copy the images of every project build under some folders into one folder
  compare   compare the collected folders of several runners

  python .github/scripts/compare_firmware.py collect --out firmware examples tests/projects
  python .github/scripts/compare_firmware.py compare artifacts [--strict]

`collect` writes <out>/<project>/<environment>/<image>; the projects of the
folders it is given need different names. `compare` takes a
folder holding one such folder per runner (as actions/download-artifact
writes them, named firmware-<runner>) and prints a Markdown report. It exits 0
unless --strict is given and an image differs or is missing.

The .elf files are collected too, for closer analysis, but not compared:
their debug sections hold the build paths of every host.

Standard library only.
"""

import argparse
import fnmatch
import hashlib
import io
import os
import re
import shutil
import sys
import zipfile

# What the builder writes into .pio/build/<environment>/: the ELF, the raw
# and Intel HEX images, the nRF52 DFU package and the Apollo3 OTA package
# (firmware_Nonsecure_OTA_Package_UART.bin).
IMAGE_PATTERNS = ("firmware.elf", "firmware.bin", "firmware.hex", "firmware.zip",
                  "*_OTA_Package_UART.bin")
NOT_COMPARED = (".elf",)
ARTIFACT_PREFIX = "firmware-"
REFERENCE_RUNNER = "ubuntu-latest"
MIN_STRING = 6
MAX_LISTED = 40
_PRINTABLE_RUN = re.compile(rb"[\x20-\x7e]{%d,}" % MIN_STRING)


def is_image(name):
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in IMAGE_PATTERNS)


def collect(out_dir, examples_dir):
    """Copy every example's images to out_dir/<example>/<environment>/; returns their count."""
    count = 0
    for example in sorted(os.listdir(examples_dir)):
        build_root = os.path.join(examples_dir, example, ".pio", "build")
        if not os.path.isdir(build_root):
            continue
        for env_name in sorted(os.listdir(build_root)):
            build_dir = os.path.join(build_root, env_name)
            if not os.path.isdir(build_dir):
                continue
            for name in sorted(os.listdir(build_dir)):
                if is_image(name) and os.path.isfile(os.path.join(build_dir, name)):
                    dest = os.path.join(out_dir, example, env_name)
                    os.makedirs(dest, exist_ok=True)
                    shutil.copy2(os.path.join(build_dir, name), os.path.join(dest, name))
                    count += 1
    return count


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def runners(root):
    """{runner: folder} for each firmware-<runner> folder under root."""
    found = {}
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if os.path.isdir(path):
            label = name[len(ARTIFACT_PREFIX):] if name.startswith(ARTIFACT_PREFIX) else name
            found[label] = path
    return found


def images(folder):
    """Relative paths (with forward slashes) of the compared images in folder."""
    result = []
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames.sort()
        for name in sorted(filenames):
            if is_image(name) and not name.endswith(NOT_COMPARED):
                rel = os.path.relpath(os.path.join(dirpath, name), folder)
                result.append(rel.replace(os.sep, "/"))
    return result


def image_bytes(path):
    """The bytes worth searching for strings: HEX records decoded, ZIP members unpacked."""
    if path.endswith(".hex"):
        return _hex_data(path)
    if path.endswith(".zip"):
        out = io.BytesIO()
        with zipfile.ZipFile(path) as z:
            for name in sorted(z.namelist()):
                out.write(name.encode("utf-8") + b"\0")
                out.write(z.read(name))
                out.write(b"\0")
        return out.getvalue()
    with open(path, "rb") as f:
        return f.read()


def _hex_data(path):
    out = bytearray()
    with open(path, "r") as f:
        for line in f:
            line = line.strip()
            if not line.startswith(":"):
                continue
            try:
                record = bytes.fromhex(line[1:])
            except ValueError:
                continue
            if len(record) >= 5 and record[3] == 0x00:
                out += record[4:4 + record[0]]
            elif len(record) >= 5 and record[3] in (0x02, 0x04):
                # A new segment or upper address: keep strings from different
                # segments apart.
                out += b"\0"
    return bytes(out)


def strings_of(data):
    return set(m.group().decode("ascii") for m in _PRINTABLE_RUN.finditer(data))


def looks_like_path(text):
    return "/" in text or "\\" in text


def strings_diff(path_a, path_b):
    """(strings only in a, strings only in b), each sorted."""
    a, b = strings_of(image_bytes(path_a)), strings_of(image_bytes(path_b))
    return sorted(a - b), sorted(b - a)


def classify(only_a, only_b):
    both = only_a + only_b
    if not both:
        return "no printable strings differ"
    if all(looks_like_path(s) for s in both):
        return "only path strings differ"
    return "**strings other than paths differ**"


def compare(root, expected=()):
    """Returns (number of differing or missing images, Markdown report).

    expected lists the runners that should have uploaded images. One without
    an artifact (its job failed before the upload) is reported as missing,
    with every image counted, rather than left out of the comparison.
    """
    found = runners(root)
    if not found:
        return 1, "**No firmware artifacts found.**\n"
    absent = [label for label in expected if label not in found]
    labels = list(found) + absent
    reference = REFERENCE_RUNNER if REFERENCE_RUNNER in found else list(found)[0]
    per_runner = {label: set(images(path)) for label, path in found.items()}
    per_runner.update((label, set()) for label in absent)
    all_images = sorted(set().union(*per_runner.values()))
    if not all_images:
        return 1, "**No firmware images in the artifacts of %s.**\n" % ", ".join(found)

    rows, details = [], []
    differing = 0
    for rel in all_images:
        digests = {}
        for label in labels:
            in_runner = rel in per_runner[label]
            digests[label] = sha256_of(os.path.join(found[label], *rel.split("/"))) if in_runner else None
        present = [d for d in digests.values() if d]
        same = len(present) == len(labels) and len(set(present)) == 1
        if not same:
            differing += 1
        rows.append("| `%s` | %s | %s |" % (
            rel, " | ".join("`%s`" % digests[l][:12] if digests[l] else "missing" for l in labels),
            "yes" if same else "**no**"))
        if same or digests.get(reference) is None:
            continue
        for label in labels:
            if label == reference or digests[label] in (None, digests[reference]):
                continue
            only_ref, only_other = strings_diff(
                os.path.join(found[reference], *rel.split("/")),
                os.path.join(found[label], *rel.split("/")))
            details.append("")
            details.append("### `%s`: %s vs %s (%s)" % (rel, reference, label, classify(only_ref, only_other)))
            for side, items in ((reference, only_ref), (label, only_other)):
                if not items:
                    continue
                details.append("")
                details.append("Only in %s (%d):" % (side, len(items)))
                details.append("")
                details.append("```")
                details.extend(items[:MAX_LISTED])
                if len(items) > MAX_LISTED:
                    details.append("... and %d more" % (len(items) - MAX_LISTED))
                details.append("```")

    if differing:
        status = "**%d of %d images differ between runners or are missing.**" % (differing, len(all_images))
    else:
        status = "**All %d images are identical on every runner.**" % len(all_images)
    if absent:
        status += "\n\n**No artifact from %s:** its build job stopped before uploading one." % ", ".join(absent)
    lines = [
        "## Firmware comparison",
        "",
        status,
        "",
        "Runners: %s. Reference for the strings diff: %s. The `.elf` files are not compared "
        "(their debug sections hold host paths)." % (", ".join(labels), reference),
        "",
        "| Image | %s | Same |" % " | ".join(labels),
        "|---|%s---|" % ("---|" * len(labels)),
    ] + rows + details
    return differing, "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("collect", help="copy the project builds' images into one folder")
    p.add_argument("folders", nargs="+", help="folders holding the projects")
    p.add_argument("--out", required=True, help="destination folder")
    p = sub.add_parser("compare", help="compare the collected images of several runners")
    p.add_argument("root", help="folder holding one firmware-<runner> folder per runner")
    p.add_argument("--strict", action="store_true", help="exit 1 if any image differs or is missing")
    p.add_argument("--expect", default="", metavar="RUNNERS",
                   help="comma-separated runners that should have an artifact; missing ones are reported")
    args = parser.parse_args(argv)

    if args.command == "collect":
        built = [name for folder in args.folders for name in sorted(os.listdir(folder))
                 if os.path.isdir(os.path.join(folder, name, ".pio", "build"))]
        clashes = sorted({name for name in built if built.count(name) > 1})
        if clashes:
            print("error: more than one folder has a built project named %s" % ", ".join(clashes),
                  file=sys.stderr)
            return 1
        count = sum(collect(args.out, folder) for folder in args.folders)
        print("collected %d files into %s" % (count, args.out))
        return 0 if count else 1
    differing, report = compare(args.root, [r for r in args.expect.split(",") if r])
    sys.stdout.write(report)
    return 1 if (args.strict and differing) else 0


if __name__ == "__main__":
    sys.exit(main())

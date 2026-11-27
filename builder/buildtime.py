"""
Build timestamp for RUI3 firmware.

Each BSP variant ships a version.c whose BUILD_DATE and BUILD_TIME macros the
firmware reports (for example through AT commands). The Arduino IDE rewrites
them in place before every build with RAK's buildtime tool; here the same
substitution is written to a copy, so the installed package stays untouched.
Pure Python, so it behaves the same on every host.

The stamp is the local time of the build, as in the Arduino IDE. When
SOURCE_DATE_EPOCH is set (seconds since 1970-01-01 UTC, the convention of
reproducible-builds.org), that moment is stamped instead, in UTC so the result
does not depend on the host's time zone. Two builds of the same sources with the
same SOURCE_DATE_EPOCH then give byte-identical images, on any machine.
"""

import os
import re
import time

SOURCE_DATE_EPOCH = "SOURCE_DATE_EPOCH"

_DATE_RE = re.compile(r'^(\s*#\s*define\s+BUILD_DATE\s+)"[^"]*"', re.MULTILINE)
_TIME_RE = re.compile(r'^(\s*#\s*define\s+BUILD_TIME\s+)"[^"]*"', re.MULTILINE)


def build_time(environ=None):
    """The time to stamp: SOURCE_DATE_EPOCH in UTC when set, else the local time."""
    environ = os.environ if environ is None else environ
    value = environ.get(SOURCE_DATE_EPOCH, "").strip()
    if not value:
        return time.localtime()
    try:
        return time.gmtime(int(value))
    except (ValueError, OverflowError, OSError):
        # A silently ignored value would give a build that looks reproducible
        # but is not, so a malformed one stops the build.
        raise ValueError("%s must be a whole number of seconds since 1970-01-01 UTC, got %r"
                         % (SOURCE_DATE_EPOCH, value))


def generate_version_source(template_path, output_path, now=None):
    """Write template_path to output_path with the build date and time stamped in.

    now is a time.struct_time; by default, build_time() decides.
    """
    now = build_time() if now is None else now
    with open(template_path, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()
    content = _DATE_RE.sub(r'\g<1>"%s"' % time.strftime("%Y%m%d", now), content)
    content = _TIME_RE.sub(r'\g<1>"%s"' % time.strftime("%H%M%S", now), content)

    output_dir = os.path.dirname(output_path)
    if output_dir and not os.path.isdir(output_dir):
        os.makedirs(output_dir)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(content)

"""
Hardware session runner: install, build, upload and check RUI3 boards on one
machine, the way a user of the platform would.

It runs on Windows, macOS and Linux, in the account being tested: PlatformIO
Core from its official installer, the platform from its archive or Git URL,
and the examples copied out of the installed platform and built there. With
--flash it also uploads to the connected boards and checks that each new
image runs: the board must answer AT+BUILDTIME=? with the date and time the
build stamped into its version.c. Every upload build gets a fresh
SOURCE_DATE_EPOCH, which a platform that supports it stamps in UTC; releases
without that support (v4.3.0) stamp the local time instead, and the report
says which of the two happened.

    python hwtest.py facts                          # this machine, as the report records it
    python hwtest.py ports                          # serial ports, and which board answers on each
    python hwtest.py session --ref v4.3.1           # install, build, find the boards
    python hwtest.py session --ref v4.3.1 --flash   # ...then upload to each board and check it
    python hwtest.py bootcheck --board rak4631      # the ports before and after at+boot

Each command writes a report folder (report.md, session.json and one log per
command it ran) under <work>/reports, or under --out. The report masks the
user name and home folder; the logs do not.

Only the standard library is needed until a serial port is opened. pyserial
is needed from then on; PlatformIO's own Python has it, so the script runs
itself again with that Python, installing PlatformIO first if needed.
Python 3.8 or later.
"""

# The standard library's platform module is deliberately not used: run from
# the repository root (tests included), the platform's own platform.py would
# be imported in its place.
import argparse
import collections
import datetime
import getpass
import json
import os
import re
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

REPO = "RAKWireless/platform-rakwireless-rui3"
PLATFORM_NAME = "rakwireless-rui3"
INSTALLER_URL = ("https://raw.githubusercontent.com/platformio/"
                 "platformio-core-installer/master/get-platformio.py")
EXAMPLES = ("system-info", "lorawan-otaa")
FLASH_EXAMPLE = "system-info"
DEFAULT_BOARDS = ("rak3172", "rak4631", "rak11720")
# Used when the installed platform's board files cannot be read.
FALLBACK_HWIDS = {
    "rak3172": [(0x1A86, 0x7523)],
    "rak4631": [(0x1915, 0x521F)],
    "rak11720": [(0x1A86, 0x7523)],
}
FALLBACK_PROTOCOLS = {"rak3172": "ymodem", "rak4631": "nrfutil", "rak11720": "amota"}
BAUDRATE = 115200
TAG_RE = re.compile(r"^v\d+\.\d+\.\d+")
BUILDTIME_RE = re.compile(br"AT\+BUILDTIME=(\d{8}-\d{6})")
# With echo on (ATE), the console repeats the query "AT+VER=?" before the answer.
VERSION_RE = re.compile(br"AT\+VER=([^?\s]\S*)")
# What the nRF52 uploader sends to restart RUI3 into its bootloader.
AT_BOOT = (b"\r", b"\n", b"at\r\n", b"at+boot\r\n")
# Set when the script runs itself again with PlatformIO's Python after
# installing PlatformIO, so the session can still report that install.
BOOTSTRAP_ENV = "RUI3_HWTEST_BOOTSTRAP"
IS_WINDOWS = os.name == "nt"
IS_MACOS = sys.platform == "darwin"
SERIAL_COMMANDS = ("ports", "bootcheck", "session")

Run = collections.namedtuple("Run", "code output seconds log")


# --- Paths and platform specs -------------------------------------------------

def core_dir(environ=None):
    environ = os.environ if environ is None else environ
    return environ.get("PLATFORMIO_CORE_DIR") or os.path.join(os.path.expanduser("~"), ".platformio")


def pio_paths(core, windows=IS_WINDOWS):
    """PlatformIO's own Python and pio executable inside core."""
    scripts, exe = ("Scripts", ".exe") if windows else ("bin", "")
    penv = os.path.join(core, "penv", scripts)
    return os.path.join(penv, "python" + exe), os.path.join(penv, "pio" + exe)


def documents_dir():
    """The Documents folder, found the way PlatformIO finds it for new projects
    (on Windows it may have moved, into OneDrive for example)."""
    if IS_WINDOWS:
        try:
            import ctypes.wintypes
            buf = ctypes.create_unicode_buffer(ctypes.wintypes.MAX_PATH)
            ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf)  # CSIDL_PERSONAL
            if buf.value:
                return buf.value
        except Exception:  # noqa: BLE001 - fall back to the plain path
            pass
    return os.path.join(os.path.expanduser("~"), "Documents")


def default_work_dir():
    # Where the PlatformIO IDE puts new projects, so build paths are as long as a user's.
    return os.path.join(documents_dir(), "PlatformIO", "Projects", "rui3-hwtest")


def default_ref(script_path=None):
    """v<version> from the platform.json beside this script or one folder up."""
    here = os.path.dirname(os.path.abspath(script_path or __file__))
    for folder in (here, os.path.dirname(here)):
        path = os.path.join(folder, "platform.json")
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                version = json.load(f).get("version")
            if version:
                return "v" + version.split("+")[0]
    return None


def spec_url(form, ref, repo=REPO):
    """The platform URL a user writes in platformio.ini, for a tag or a branch."""
    if form == "git":
        return "https://github.com/%s.git#%s" % (repo, ref)
    if form == "archive":
        kind = "tags" if TAG_RE.match(ref) else "heads"
        return "https://github.com/%s/archive/refs/%s/%s.zip" % (repo, kind, ref)
    raise ValueError("unknown install form %r" % form)


def install_forms(choice, git_present, windows=IS_WINDOWS):
    """Which install forms to test. "auto" follows the README: the archive URL
    on Windows (which must work without Git), the Git URL elsewhere. Windows
    also gets the Git form when Git happens to be installed."""
    if choice == "both":
        return ["archive", "git"]
    if choice in ("archive", "git"):
        return [choice]
    if windows:
        return ["archive", "git"] if git_present else ["archive"]
    return ["git"]


def _same_spec(a, b):
    def norm(s):
        return s[4:] if s.startswith("git+") else s
    return norm(a) == norm(b)


def find_platform_dir(core, spec):
    """The folder PlatformIO installed spec into."""
    if spec.startswith("symlink://"):
        return spec[len("symlink://"):]
    if os.path.isdir(spec):
        return spec
    root = os.path.join(core, "platforms")
    candidates = []
    for name in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        path = os.path.join(root, name)
        if not os.path.isdir(path) or not (name == PLATFORM_NAME or name.startswith(PLATFORM_NAME + "@")):
            continue
        try:
            with open(os.path.join(path, ".piopm"), encoding="utf-8") as f:
                uri = (json.load(f).get("spec") or {}).get("uri")
        except (OSError, ValueError):
            uri = None
        if uri and _same_spec(uri, spec):
            return path
        candidates.append(path)
    # Otherwise the copy installed last.
    return max(candidates, key=os.path.getmtime) if candidates else None


def rewrite_platform(ini_text, spec):
    """platformio.ini with every `platform =` line pointing at spec."""
    return re.sub(r"(?m)^([ \t]*platform[ \t]*=[ \t]*).*?(\r?)$",
                  lambda m: m.group(1) + spec + m.group(2), ini_text)


def make_project(platform_dir, example, spec, dest):
    """Copy an example out of the installed platform and point it at spec."""
    src = os.path.join(platform_dir, "examples", example)
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    shutil.copytree(src, dest, ignore=shutil.ignore_patterns(".pio"))
    ini = os.path.join(dest, "platformio.ini")
    with open(ini, encoding="utf-8", newline="") as f:
        text = f.read()
    with open(ini, "w", encoding="utf-8", newline="") as f:
        f.write(rewrite_platform(text, spec))
    return dest


def project_envs(project):
    with open(os.path.join(project, "platformio.ini"), encoding="utf-8") as f:
        return re.findall(r"(?m)^\[env:([^\]]+)\]", f.read())


def board_manifest(board, platform_dir=None):
    if platform_dir:
        try:
            with open(os.path.join(platform_dir, "boards", board + ".json"), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            pass
    return {}


def board_hwids(board, platform_dir=None):
    pairs = board_manifest(board, platform_dir).get("build", {}).get("hwids")
    if pairs:
        try:
            return [(int(vid, 16), int(pid, 16)) for vid, pid in pairs]
        except (TypeError, ValueError):
            pass
    return FALLBACK_HWIDS.get(board, [])


def board_protocol(board, platform_dir=None):
    protocol = board_manifest(board, platform_dir).get("upload", {}).get("protocol")
    return protocol or FALLBACK_PROTOCOLS.get(board)


def expected_buildtime(epoch):
    """What AT+BUILDTIME=? reports for a build stamped with SOURCE_DATE_EPOCH=epoch."""
    return time.strftime("%Y%m%d-%H%M%S", time.gmtime(epoch))


def version_c_path(project, env_name):
    """The version.c the builder stamps for env_name, holding the build date and
    time the firmware reports with AT+BUILDTIME=?."""
    return os.path.join(project, ".pio", "build", env_name, "FrameworkRUI3Version", "version.c")


_STAMP_RE = re.compile(r'^\s*#\s*define\s+BUILD_(DATE|TIME)\s+"(\d+)"', re.MULTILINE)


def stamped_buildtime(path):
    """The stamp in a built version.c, as AT+BUILDTIME=? gives it
    ("20261130-101500"), or None when the file is missing or has no stamp."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            found = dict(_STAMP_RE.findall(f.read()))
    except OSError:
        return None
    if len(found.get("DATE", "")) == 8 and len(found.get("TIME", "")) == 6:
        return "%s-%s" % (found["DATE"], found["TIME"])
    return None


# --- Running commands ----------------------------------------------------------

def _echo(text):
    try:
        sys.stdout.write(text)
    except UnicodeEncodeError:
        sys.stdout.write(text.encode("ascii", "replace").decode("ascii"))
    sys.stdout.flush()


def kill_tree(proc):
    """Stop proc and every process it started. PlatformIO builds and uploads
    in child processes: killing only the one started here would leave them
    running, holding the board's port and the output pipe, and the read loop
    would wait for them however long they take."""
    if IS_WINDOWS:
        subprocess.call(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # stream() gives it a session of its own
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def stream(cmd, log_path, env=None, timeout=None, echo=True):
    """Run cmd, copying its output to log_path and the console."""
    start = time.time()
    child_env = dict(os.environ if env is None else env)
    # Children print UTF-8 whatever the console's code page is.
    child_env["PYTHONIOENCODING"] = "utf-8"
    child_env["PYTHONUNBUFFERED"] = "1"
    lines = []
    with open(log_path, "w", encoding="utf-8", newline="\n") as log:
        log.write("$ %s\n\n" % subprocess.list2cmdline(cmd))
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    env=child_env, universal_newlines=True,
                                    encoding="utf-8", errors="replace",
                                    start_new_session=not IS_WINDOWS)
        except OSError as exc:
            log.write("cannot start: %s\n" % exc)
            if echo:
                _echo("cannot start %s: %s\n" % (cmd[0], exc))
            return Run(None, "cannot start: %s" % exc, 0.0, log_path)
        stopped = []

        def stop():
            stopped.append(True)
            kill_tree(proc)

        timer = threading.Timer(timeout, stop) if timeout else None
        if timer:
            timer.daemon = True
            timer.start()
        try:
            with proc.stdout:
                for line in proc.stdout:
                    lines.append(line)
                    log.write(line)
                    if echo:
                        _echo(line)
        except KeyboardInterrupt:
            # In a session of their own, the children do not get the Ctrl+C.
            kill_tree(proc)
            raise
        code = proc.wait()
        if timer:
            timer.cancel()
        seconds = time.time() - start
        if stopped:
            log.write("\n[stopped after %d s]\n" % timeout)
            code = None
        log.write("\n[exit %s after %.1f s]\n" % (code, seconds))
    return Run(code, "".join(lines), seconds, log_path)


def _capture(cmd, timeout=60):
    """The stripped output of cmd, or None when it fails or cannot run."""
    try:
        done = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              universal_newlines=True, encoding="utf-8", errors="replace",
                              timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def download(url, path, runner=subprocess.run):
    try:
        with urllib.request.urlopen(url, timeout=60) as response, open(path, "wb") as f:
            shutil.copyfileobj(response, f)
    except urllib.error.URLError as exc:
        # A fresh Windows installs most root certificates only when its own TLS
        # stack first needs one, and Python's OpenSSL cannot ask for that. A
        # download through PowerShell can: it fetches the missing root (as a
        # first browser visit would), and Python's later downloads work too.
        if not (IS_WINDOWS and isinstance(exc.reason, ssl.SSLCertVerificationError)):
            raise
        _echo("Python cannot verify %s yet; downloading it with PowerShell\n" % url)
        quote = lambda s: "'%s'" % s.replace("'", "''")  # noqa: E731
        runner(["powershell", "-NoProfile", "-Command",
                "Invoke-WebRequest -UseBasicParsing -Uri %s -OutFile %s" % (quote(url), quote(path))],
               check=True)


class Session(object):
    """One report folder: logs, collected data, failures."""

    def __init__(self, out_dir, argv):
        self.out_dir = out_dir
        self.log_dir = os.path.join(out_dir, "logs")
        os.makedirs(self.log_dir, exist_ok=True)
        self.started = time.time()
        self.failures = []
        self.skipped = []
        self._names = set()
        self.data = collections.OrderedDict()
        self.data["command"] = "hwtest.py " + subprocess.list2cmdline(argv)
        self.data["started"] = _utc(self.started)

    def log_path(self, name):
        base = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-") or "log"
        candidate, n = base, 2
        while candidate in self._names:
            candidate, n = "%s-%d" % (base, n), n + 1
        self._names.add(candidate)
        return os.path.join(self.log_dir, candidate + ".log")

    def rel(self, path):
        return os.path.relpath(path, self.out_dir).replace("\\", "/")

    def run(self, cmd, name, env=None, timeout=None):
        _echo("\n==> %s\n" % name)
        return stream(cmd, self.log_path(name), env=env, timeout=timeout)

    def fail(self, what):
        self.failures.append(what)
        _echo("FAILED: %s\n" % what)

    def skip(self, what):
        self.skipped.append(what)
        _echo("Skipped: %s\n" % what)

    def finish(self, copy_to=None):
        self.data["finished"] = _utc(time.time())
        self.data["seconds"] = round(time.time() - self.started)
        self.data["failures"] = self.failures
        self.data["skipped"] = self.skipped
        masked = mask_data(self.data, make_masker())
        with open(os.path.join(self.out_dir, "session.json"), "w", encoding="utf-8") as f:
            json.dump(masked, f, indent=2)
            f.write("\n")
        with open(os.path.join(self.out_dir, "report.md"), "w", encoding="utf-8") as f:
            f.write(render_report(masked))
        _echo("\nReport: %s\n" % os.path.join(self.out_dir, "report.md"))
        if copy_to:
            dest = os.path.join(copy_to, os.path.basename(self.out_dir))
            shutil.copytree(self.out_dir, dest)
            _echo("Copied to %s\n" % dest)
        if self.failures:
            _echo("%d check(s) failed.\n" % len(self.failures))
            return 1
        _echo("Every check passed.\n")
        return 0


def _utc(seconds):
    return datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def make_masker(user=None, home=None):
    """A function that replaces the home folder with ~ and the user name with <user>."""
    user = getpass.getuser() if user is None else user
    home = os.path.expanduser("~") if home is None else home
    pairs = [(variant, "~") for variant in sorted({home, home.replace("\\", "/")}, key=len, reverse=True)
             if len(variant) > 1]
    # The user name only as a whole word: a user called "rak" would otherwise
    # turn every rak4631 into <user>4631. Names shorter than three characters
    # are left alone, as whole words they are too common ("me").
    name = re.compile(r"(?<!\w)" + re.escape(user) + r"(?!\w)") if len(user) >= 3 else None

    def mask(text):
        for old, new in pairs:
            text = text.replace(old, new)
        return name.sub("<user>", text) if name else text
    return mask


def mask_data(value, mask):
    if isinstance(value, str):
        return mask(value)
    if isinstance(value, dict):
        return collections.OrderedDict((k, mask_data(v, mask)) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return [mask_data(v, mask) for v in value]
    return value


# --- Facts ------------------------------------------------------------------------

def windows_version():
    import winreg
    try:
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion")
    except OSError:
        return "Windows"

    def get(name):
        try:
            return winreg.QueryValueEx(key, name)[0]
        except OSError:
            return None

    product = get("ProductName") or "Windows"
    build = str(get("CurrentBuildNumber") or "")
    if build.isdigit() and int(build) >= 22000:
        # Windows 11 still names itself "Windows 10" in this key.
        product = product.replace("Windows 10", "Windows 11")
    ubr = get("UBR")
    full_build = "%s.%s" % (build, ubr) if ubr is not None else build
    return " ".join(x for x in (product, get("DisplayVersion") or "", "(build %s)" % full_build) if x)


def long_paths_enabled():
    import winreg
    try:
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem")
        return bool(winreg.QueryValueEx(key, "LongPathsEnabled")[0])
    except OSError:
        return False


def system_name():
    if IS_WINDOWS:
        return windows_version()
    if IS_MACOS:
        version = _capture(["sw_vers", "-productVersion"]) or "?"
        build = _capture(["sw_vers", "-buildVersion"])
        return "macOS %s%s" % (version, " (%s)" % build if build else "")
    try:
        with open("/etc/os-release", encoding="utf-8") as f:
            for line in f:
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return sys.platform


def virtualization():
    if IS_WINDOWS:
        return _capture(["powershell", "-NoProfile", "-Command",
                         "$c = Get-CimInstance Win32_ComputerSystem; $c.Manufacturer + ' / ' + $c.Model"])
    if IS_MACOS:
        model = _capture(["sysctl", "-n", "hw.model"]) or "?"
        vm = _capture(["sysctl", "-n", "kern.hv_vmm_present"]) == "1"
        return model + (", virtual machine" if vm else "")
    return _capture(["systemd-detect-virt"]) or "none"


def machine():
    if IS_WINDOWS:
        # A 32-bit Python on 64-bit Windows sees x86 in PROCESSOR_ARCHITECTURE.
        return os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE", "?")
    return os.uname().machine


def _under(path, root):
    path = os.path.normcase(os.path.abspath(path))
    root = os.path.normcase(os.path.abspath(root)).rstrip("\\/")
    return path == root or path.startswith(root + os.sep)


def collect_facts(work_dir, core):
    user = getpass.getuser()
    home = os.path.expanduser("~")
    temp = tempfile.gettempdir()
    facts = collections.OrderedDict()
    facts["System"] = system_name()
    facts["Architecture"] = machine()
    facts["Machine"] = virtualization()
    facts["Python running this script"] = "%d.%d.%d (%s)" % (sys.version_info[:3] + (sys.executable,))
    facts["User name length"] = len(user)
    facts["User name has a space"] = " " in user
    facts["User name has non-ASCII characters"] = any(ord(c) > 127 for c in user)
    for label, path in (("Home folder", home), ("Work folder", work_dir),
                        ("PlatformIO core folder", core), ("Temporary folder", temp)):
        facts[label] = "%s (%d characters)" % (path, len(path))
    facts["Git"] = _capture(["git", "--version"]) or "not installed"
    if IS_WINDOWS:
        facts["LongPathsEnabled"] = long_paths_enabled()
        roots = sorted({os.environ[k] for k in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")
                        if os.environ.get(k)})
        facts["OneDrive"] = ", ".join(roots) or "not set up"
        facts["Work folder under OneDrive"] = any(_under(work_dir, r) for r in roots)
    if IS_MACOS:
        facts["Command Line Tools"] = _capture(["xcode-select", "-p"]) or "not installed"
        facts["Running under Rosetta"] = _capture(["sysctl", "-n", "sysctl.proc_translated"]) == "1"
    pio = pio_paths(core)[1]
    facts["PlatformIO"] = (_capture([pio, "--version"]) if os.path.isfile(pio) else None) or "not installed"
    return facts


# --- Serial ports ---------------------------------------------------------------------

def have_serial():
    try:
        import serial.tools.list_ports  # noqa: F401
    except ImportError:
        return False
    return True


def _serial_errors():
    try:
        import serial
        return (serial.SerialException, OSError)
    except ImportError:
        return (OSError,)


def list_ports():
    from serial.tools import list_ports as lp
    ports = []
    for p in sorted(lp.comports(), key=lambda p: p.device):
        ports.append(collections.OrderedDict([
            ("device", p.device),
            ("vid_pid", "%04X:%04X" % (p.vid, p.pid) if p.vid is not None else ""),
            ("serial_number", p.serial_number or ""),
            ("description", p.description or ""),
            ("manufacturer", p.manufacturer or ""),
            ("location", p.location or ""),
        ]))
    return ports


def matching_ports(ports, hwids):
    wanted = {"%04X:%04X" % pair for pair in hwids}
    return [p for p in ports if p["vid_pid"] in wanted]


def diff_ports(before, after):
    """(gone, appeared): port records in one list whose device is not in the other."""
    names_before = {p["device"] for p in before}
    names_after = {p["device"] for p in after}
    return ([p for p in before if p["device"] not in names_after],
            [p for p in after if p["device"] not in names_before])


def driver_hint(device, system=sys.platform):
    """Which macOS driver a serial device name comes from."""
    if system != "darwin":
        return ""
    name = os.path.basename(device)
    for prefix, driver in (("cu.wchusbserial", "WCH's driver"), ("tty.wchusbserial", "WCH's driver"),
                           ("cu.usbserial", "Apple's built-in driver"),
                           ("tty.usbserial", "Apple's built-in driver"),
                           ("cu.usbmodem", "Apple's CDC ACM driver"),
                           ("tty.usbmodem", "Apple's CDC ACM driver")):
        if name.startswith(prefix):
            return driver
    return ""


# pnputil prints its labels in the Windows display language ("Instance ID",
# "Id. de instancia", ...), but always prints the fields in this order.
PNPUTIL_FIELDS = ("Instance ID", "Device Description", "Class Name", "Class GUID",
                  "Manufacturer Name", "Status", "Driver Name")
_INSTANCE_ID_RE = re.compile(r"^[A-Za-z0-9_]+\\\S")


def parse_pnputil(text):
    """Device records from `pnputil /enum-devices` output, one dict per device,
    keyed by the English labels whatever the display language.

    A record starts at a line whose value is a device instance id
    (ENUMERATOR\\...) and ends at a blank line. English labels name their own
    field; others are named by position, and past Status only an .inf file is
    taken for the driver (a problem device lists its problem code first).
    """
    devices, current, position = [], None, 0
    for line in text.splitlines():
        if not line.strip():
            current = None
            continue
        key, sep, value = line.partition(":")
        if not sep:
            continue
        key, value = key.strip(), value.strip()
        if current is None:
            if not _INSTANCE_ID_RE.match(value):
                continue  # the title line, or anything before the first record
            current, position = collections.OrderedDict(), 0
            devices.append(current)
        if key in PNPUTIL_FIELDS:
            name = key
        elif position < PNPUTIL_FIELDS.index("Driver Name"):
            name = PNPUTIL_FIELDS[position]
        elif value.lower().endswith(".inf"):
            name = "Driver Name"
        else:
            name = key
        current[name] = value
        position += 1
    return devices


def pnputil_ports(session, name):
    run = session.run(["pnputil", "/enum-devices", "/connected", "/class", "Ports"], name)
    return {"log": session.rel(run.log), "devices": parse_pnputil(run.output) if run.code == 0 else []}


def open_serial(port, seconds=10.0, opener=None):
    """Open port, retrying while it is missing or busy: right after a restart,
    Windows lists a port before it can be opened."""
    if opener is None:
        import serial

        def opener():
            return serial.Serial(port=port, baudrate=BAUDRATE, timeout=0.1)
    deadline = time.time() + seconds
    while True:
        try:
            return opener()
        except _serial_errors():
            if time.time() > deadline:
                raise
            time.sleep(0.5)


def read_for(ser, seconds, until=()):
    """What the device sends within seconds, returning early once any of the
    byte strings in until has arrived."""
    data = bytearray()
    deadline = time.time() + seconds
    while time.time() < deadline:
        chunk = ser.read(ser.in_waiting or 1)
        if chunk:
            data += chunk
            if any(marker in data for marker in until):
                break
    return bytes(data)


def at_query(ser, command, pattern, wait=2.0):
    """Send one AT command; (the pattern's first group, or None; the raw reply)."""
    # A blank line first ends whatever the console holds; its own reply is
    # discarded, so it cannot end the wait for the real one.
    ser.write(b"\r\n")
    time.sleep(0.2)
    ser.reset_input_buffer()
    ser.write(command + b"\r\n")
    reply = read_for(ser, wait, until=(b"OK\r\n", b"ERROR"))
    match = pattern.search(reply)
    return (match.group(1).decode("ascii", "replace") if match else None), reply


def board_status(port, seconds=15.0, opener=None, wait=2.0):
    """The firmware version and build time a board reports on port, asking
    until both answered or seconds have passed (wait is per question)."""
    status = collections.OrderedDict([("version", None), ("buildtime", None), ("error", None)])
    try:
        ser = open_serial(port, seconds, opener)
    except _serial_errors() as exc:
        status["error"] = "cannot open: %s" % exc
        return status
    deadline = time.time() + seconds
    try:
        with ser:
            while time.time() < deadline and (status["version"] is None or status["buildtime"] is None):
                if status["version"] is None:
                    status["version"] = at_query(ser, b"AT+VER=?", VERSION_RE, wait)[0]
                if status["buildtime"] is None:
                    status["buildtime"] = at_query(ser, b"AT+BUILDTIME=?", BUILDTIME_RE, wait)[0]
    except _serial_errors() as exc:
        status["error"] = "serial error: %s" % exc
        return status
    if status["version"] is None and status["buildtime"] is None:
        status["error"] = "no AT answer"
    return status


def version_matches(board, version):
    return bool(version) and board.upper() in version.upper()


def in_application(version):
    """Whether an AT+VER=? answer comes from RUI3 firmware rather than the
    RUI3 bootloader (RUI_BOOT_...) or nothing."""
    return bool(version) and not version.upper().startswith("RUI_BOOT")


def assign_boards(boards, ports, statuses, hwids_for, overrides=None):
    """board -> (port device or None, reason)."""
    overrides = overrides or {}
    result = collections.OrderedDict()
    for board in boards:
        if board in overrides:
            result[board] = (overrides[board], "given with --port")
            continue
        candidates = matching_ports(ports, hwids_for(board))
        if not candidates:
            result[board] = (None, "not connected (no port with its USB ids)")
            continue
        answered = [p["device"] for p in candidates
                    if version_matches(board, statuses.get(p["device"], {}).get("version"))]
        if len(answered) == 1:
            result[board] = (answered[0], "answers AT+VER=? as this board")
            continue
        if len(answered) > 1:
            result[board] = (None, "several ports answer as this board (%s): use --port" % ", ".join(answered))
            continue
        shared = [b for b in boards if b != board and set(hwids_for(b)) & set(hwids_for(board))]
        # A RUI3 bootloader answers AT+VER=? with its own version
        # (RUI_BOOT_0.7_nRF52840), not the board's: as good as no answer here.
        silent = [p["device"] for p in candidates
                  if not in_application(statuses.get(p["device"], {}).get("version"))]
        if len(candidates) == 1 and silent and not shared:
            result[board] = (candidates[0]["device"],
                             "the only port with its USB ids (no answer from its firmware, "
                             "maybe in its bootloader)")
        else:
            result[board] = (None, "no port answers as this board: use --port %s=PORT" % board)
    return result


def port_after(port, hwids, seconds=30.0, lister=None):
    """The board's port once it is back: the same name, or else the only port
    with its USB ids. None if neither appears within seconds."""
    lister = lister or list_ports
    deadline = time.time() + seconds
    while True:
        ports = lister()
        if any(p["device"] == port for p in ports):
            return port
        matches = matching_ports(ports, hwids)
        if len(matches) == 1:
            return matches[0]["device"]
        if time.time() > deadline:
            return None
        time.sleep(0.5)


# --- Checks -----------------------------------------------------------------------------

def bootcheck(session, board, port, hwids, wait=15.0):
    """Restart the board into its bootloader with at+boot and record what the
    port list does: which port goes, which comes back, with which USB ids and
    serial number. The board stays in its bootloader until the next upload."""
    result = collections.OrderedDict([("board", board), ("port", port)])
    result["before"] = list_ports()
    if IS_WINDOWS:
        result["pnputil_before"] = pnputil_ports(session, "pnputil-before-at-boot-%s" % board)
    _echo("\n==> at+boot on %s, then watching the ports for %d s\n" % (port, wait))
    start = time.time()
    try:
        with open_serial(port, 5.0) as ser:
            for chunk in AT_BOOT:
                ser.write(chunk)
            time.sleep(0.5)
    except _serial_errors() as exc:
        result["error"] = "cannot send at+boot: %s" % exc
        session.fail("%s: cannot send at+boot on %s" % (board, port))
        return result
    events, last = [], result["before"]
    while time.time() - start < wait:
        now = list_ports()
        gone, appeared = diff_ports(last, now)
        for p in gone:
            events.append(_event(start, "gone", p))
        for p in appeared:
            events.append(_event(start, "appeared", p))
        last = now
        time.sleep(0.2)
    result["events"] = events
    result["after"] = last
    if IS_WINDOWS:
        result["pnputil_after"] = pnputil_ports(session, "pnputil-after-at-boot-%s" % board)
    original = next((p for p in result["before"] if p["device"] == port), {})
    # The bootloader comes back on the board's own port or on a new one. A
    # port with the same USB ids that was there before at+boot belongs to
    # another board, and an upload to it would replace that board's firmware.
    before = set(p["device"] for p in result["before"])
    loaders = [p for p in matching_ports(last, hwids) if p["device"] == port or p["device"] not in before]
    result["bootloader_ports"] = [p["device"] for p in loaders]
    loader = next((p for p in loaders if p["device"] == port), loaders[0] if len(loaders) == 1 else None)
    result["bootloader_port"] = loader["device"] if loader else None
    if not loaders:
        result["summary"] = ("no port with the board's USB ids within %d s; on a virtual machine, "
                             "check that the USB device was passed through again" % wait)
        session.fail("%s: no bootloader port after at+boot" % board)
    elif loader is None:
        result["summary"] = ("%d new ports with the board's USB ids (%s): which one is this board's "
                             "bootloader is unknown" % (len(loaders), ", ".join(result["bootloader_ports"])))
        session.fail("%s: more than one new port after at+boot" % board)
    else:
        same_serial = loader["serial_number"] == original.get("serial_number", "")
        result["summary"] = "%s (application) -> %s (bootloader): %s; serial number %s" % (
            port, loader["device"], "same name" if loader["device"] == port else "NEW NAME",
            "the same (%s)" % (loader["serial_number"] or "none") if same_serial else
            "differs (%s -> %s)" % (original.get("serial_number") or "none", loader["serial_number"] or "none"))
    _echo("%s\n" % result["summary"])
    return result


def _event(start, kind, port):
    return collections.OrderedDict([("t", round(time.time() - start, 2)), ("change", kind),
                                    ("device", port["device"]), ("vid_pid", port["vid_pid"]),
                                    ("serial_number", port["serial_number"])])


def upload_check(session, pio, project, board, port, hwids, autodetect):
    """Upload a fresh build and check that the board reports its build time."""
    mode = "autodetect" if autodetect else "upload_port"
    epoch = int(time.time())
    record = collections.OrderedDict([("board", board), ("mode", mode), ("port", port),
                                      ("expected", None), ("fixed_time", None)])
    env = dict(os.environ, SOURCE_DATE_EPOCH=str(epoch))
    # The stamp an earlier build left must not stand in for this one's.
    version_c = version_c_path(project, board)
    if os.path.exists(version_c):
        os.remove(version_c)
    cmd = [pio, "run", "-d", project, "-e", board, "-t", "upload"]
    if not autodetect:
        cmd += ["--upload-port", port]
    run = session.run(cmd, "upload-%s-%s" % (board, mode), env=env, timeout=900)
    detected = re.search(r"Auto-detected: (\S+)", run.output)
    record["auto_detected"] = detected.group(1) if detected else None
    record["exit"] = run.code
    record["seconds"] = round(run.seconds, 1)
    record["log"] = session.rel(run.log)
    # A platform with SOURCE_DATE_EPOCH support stamps that moment in UTC, an
    # older one (v4.3.0) the local time of the build. Either way the board
    # must then report what this build stamped.
    stamped = stamped_buildtime(version_c)
    record["expected"] = stamped
    record["fixed_time"] = stamped == expected_buildtime(epoch) if stamped else None
    back = port_after(port, hwids)
    record["port_after"] = back
    status = board_status(back, 20.0) if back else {"buildtime": None, "error": "port did not come back"}
    record["reported"] = status["buildtime"]
    record["error"] = status.get("error")
    record["ok"] = run.code == 0 and stamped is not None and status["buildtime"] == stamped
    if not record["ok"]:
        session.fail("%s upload (%s): exit %s, reported %s, expected %s"
                     % (board, mode, run.code, status["buildtime"], stamped or "a stamp in version.c (none)"))
    return record


def occupied_check(session, pio, project, board, port):
    """Upload while another program holds the port, as a serial monitor would.
    On Windows a port has one owner, so the upload must stop with a clear message."""
    record = collections.OrderedDict([("board", board), ("port", port)])
    env = dict(os.environ, SOURCE_DATE_EPOCH=str(int(time.time())))
    try:
        holder = open_serial(port, 10.0)
    except _serial_errors() as exc:
        record["error"] = "cannot open the port to hold it: %s" % exc
        session.fail("%s: occupied-port check could not hold %s" % (board, port))
        return record
    try:
        run = session.run([pio, "run", "-d", project, "-e", board, "-t", "upload", "--upload-port", port],
                          "upload-%s-port-busy" % board, env=env, timeout=300)
    finally:
        holder.close()
    record["exit"] = run.code
    record["seconds"] = round(run.seconds, 1)
    record["log"] = session.rel(run.log)
    record["last_lines"] = [line for line in run.output.splitlines() if line.strip()][-8:]
    record["buildtime_after"] = board_status(port, 20.0)["buildtime"]
    # Only an uploader refused at the port passes. A timeout, a program that
    # did not start or a build error says nothing about the held port.
    refused = re.search(r"^Error: .*%s" % re.escape(port), run.output, re.MULTILINE)
    record["refused_on_port"] = bool(refused)
    if run.code == 0:
        session.fail("%s: the upload succeeded although %s was held open" % (board, port))
    elif run.code is None:
        session.fail("%s: the upload with %s held open did not finish" % (board, port))
    elif not refused:
        session.fail("%s: the upload with %s held open failed without an error about the port"
                     % (board, port))
    return record


# --- Commands -------------------------------------------------------------------------------

def _out_dir(args, work, command):
    if args.out:
        return args.out
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return os.path.join(work, "reports", "%s-%s" % (command, stamp))


def ensure_platformio(session, core, version=None):
    python, pio = pio_paths(core)
    info = collections.OrderedDict([("installed_by_this_session", False)])
    boot = os.environ.get(BOOTSTRAP_ENV)
    if boot:
        data = json.loads(boot)
        info["installed_by_this_session"] = True
        info["install_seconds"] = data.get("seconds")
        if data.get("log") and os.path.isfile(data["log"]):
            dest = session.log_path("install-platformio")
            shutil.copyfile(data["log"], dest)
            info["install_log"] = session.rel(dest)
    elif not os.path.isfile(pio):
        installer = os.path.join(tempfile.mkdtemp(prefix="hwtest-"), "get-platformio.py")
        download(INSTALLER_URL, installer)
        run = session.run([sys.executable, installer], "install-platformio")
        info["installed_by_this_session"] = True
        info["install_seconds"] = round(run.seconds)
        info["install_log"] = session.rel(run.log)
        if run.code != 0:
            info["version"] = None
            session.data["platformio"] = info
            session.fail("the PlatformIO installer stopped (exit %s)" % run.code)
            return None
    if version:
        run = session.run([python, "-m", "pip", "install", "platformio==%s" % version],
                          "install-platformio-%s" % version)
        if run.code != 0:
            session.fail("PlatformIO %s could not be installed" % version)
    run = session.run([pio, "--version"], "platformio-version")
    info["version"] = run.output.strip().splitlines()[-1] if run.code == 0 and run.output.strip() else None
    if not info["version"]:
        session.fail("PlatformIO Core is not working")
    session.data["platformio"] = info
    return pio if info["version"] else None


def bootstrap_platformio(work, core):
    """Install PlatformIO Core with this Python, so the script can run again
    with PlatformIO's Python (which has pyserial). Returns what the session
    reports about it."""
    os.makedirs(work, exist_ok=True)
    installer = os.path.join(work, "get-platformio.py")
    log = os.path.join(work, "install-platformio.log")
    _echo("pyserial is missing: installing PlatformIO Core first (%s)\n" % INSTALLER_URL)
    download(INSTALLER_URL, installer)
    run = stream([sys.executable, installer], log)
    if run.code != 0 or not os.path.isfile(pio_paths(core)[0]):
        raise SystemExit("PlatformIO Core did not install; see %s" % log)
    return {"seconds": round(run.seconds), "log": log}


def probe_boards(session, boards, ports, platform_dir, overrides):
    """Ask every port that could be one of the boards what it runs, then match boards to ports."""
    hwids = {}

    def hwids_for(board):
        if board not in hwids:
            hwids[board] = board_hwids(board, platform_dir)
        return hwids[board]

    statuses = collections.OrderedDict()
    to_probe = {p["device"] for b in boards for p in matching_ports(ports, hwids_for(b))}
    to_probe |= set(overrides.values())
    for device in sorted(to_probe):
        _echo("Asking %s for AT+VER and AT+BUILDTIME\n" % device)
        statuses[device] = board_status(device, 6.0)
    assignment = assign_boards(boards, ports, statuses, hwids_for, overrides)
    rows = []
    for board, (device, reason) in assignment.items():
        status = statuses.get(device, {}) if device else {}
        rows.append(collections.OrderedDict([
            ("board", board), ("port", device), ("reason", reason),
            ("version", status.get("version")), ("buildtime", status.get("buildtime"))]))
    session.data["boards"] = rows
    return assignment, hwids_for


def record_ports(session):
    ports = list_ports()
    session.data["ports"] = ports
    if IS_WINDOWS:
        session.data["pnputil"] = pnputil_ports(session, "pnputil-ports")
    return ports


def parse_overrides(values):
    overrides = collections.OrderedDict()
    for value in values or []:
        board, sep, port = value.partition("=")
        if not sep or not board or not port:
            raise SystemExit("--port takes BOARD=PORT, got %r" % value)
        overrides[board] = port
    return overrides


def cmd_facts(args, argv):
    work = args.work or default_work_dir()
    session = Session(_out_dir(args, work, "facts"), argv)
    session.data["facts"] = collect_facts(work, core_dir())
    return session.finish(args.copy_to)


def cmd_ports(args, argv):
    work = args.work or default_work_dir()
    session = Session(_out_dir(args, work, "ports"), argv)
    session.data["facts"] = collect_facts(work, core_dir())
    ports = record_ports(session)
    probe_boards(session, args.boards, ports, None, parse_overrides(args.port))
    return session.finish(args.copy_to)


def cmd_bootcheck(args, argv):
    work = args.work or default_work_dir()
    session = Session(_out_dir(args, work, "bootcheck"), argv)
    session.data["facts"] = collect_facts(work, core_dir())
    ports = record_ports(session)
    overrides = parse_overrides(["%s=%s" % (args.board, args.port)] if args.port else [])
    assignment, hwids_for = probe_boards(session, [args.board], ports, None, overrides)
    port, reason = assignment[args.board]
    if not port:
        session.fail("%s: %s" % (args.board, reason))
    else:
        session.data["bootchecks"] = [bootcheck(session, args.board, port, hwids_for(args.board), args.wait)]
    return session.finish(args.copy_to)


def cmd_session(args, argv):
    work = args.work or default_work_dir()
    os.makedirs(work, exist_ok=True)
    session = Session(_out_dir(args, work, "session"), argv)
    core = core_dir()
    facts = collect_facts(work, core)
    session.data["facts"] = facts
    pio = ensure_platformio(session, core, args.platformio_version)
    if not pio:
        return session.finish(args.copy_to)
    facts["PlatformIO"] = session.data["platformio"]["version"]

    if args.platform:
        specs = [("custom", args.platform)]
    else:
        ref = args.ref or default_ref()
        if not ref:
            raise SystemExit("say which platform to install: --ref TAG_OR_BRANCH or --platform SPEC")
        git_present = not facts["Git"].startswith("not ")
        specs = [(form, spec_url(form, ref, args.repo))
                 for form in install_forms(args.form, git_present)]

    platforms, builds = [], []
    flash_project = platform_dir = None
    for form, spec in specs:
        run = session.run([pio, "pkg", "install", "-g", "-p", spec], "install-platform-%s" % form)
        entry = collections.OrderedDict([("form", form), ("spec", spec), ("ok", run.code == 0),
                                         ("seconds", round(run.seconds)), ("log", session.rel(run.log))])
        platforms.append(entry)
        pdir = find_platform_dir(core, spec) if run.code == 0 else None
        if not pdir:
            session.fail("platform install (%s) from %s" % (form, spec))
            entry["ok"] = False
            continue
        entry["version"] = None
        try:
            with open(os.path.join(pdir, "platform.json"), encoding="utf-8") as f:
                entry["version"] = json.load(f).get("version")
        except (OSError, ValueError):
            pass
        for example in args.examples:
            project = make_project(pdir, example, spec, os.path.join(work, form, example))
            if example == FLASH_EXAMPLE and flash_project is None:
                flash_project, platform_dir = project, pdir
            if args.skip_build:
                continue
            for env in project_envs(project):
                run = session.run([pio, "run", "-d", project, "-e", env],
                                  "build-%s-%s-%s" % (form, example, env))
                builds.append(collections.OrderedDict([
                    ("form", form), ("example", example), ("env", env), ("ok", run.code == 0),
                    ("seconds", round(run.seconds)), ("log", session.rel(run.log))]))
                if run.code != 0:
                    session.fail("build of %s for %s (%s install)" % (example, env, form))
    session.data["platforms"] = platforms
    session.data["builds"] = builds

    ports = record_ports(session)
    overrides = parse_overrides(args.port)
    assignment, hwids_for = probe_boards(session, args.boards, ports, platform_dir, overrides)
    if not args.flash:
        return session.finish(args.copy_to)
    if not flash_project:
        session.fail("nothing to upload: the %s project was not created" % FLASH_EXAMPLE)
        return session.finish(args.copy_to)

    bootchecks, uploads, flashed = [], [], []
    for board in args.boards:
        port, reason = assignment[board]
        if not port:
            session.skip("%s uploads: %s" % (board, reason))
            continue
        hwids = hwids_for(board)
        if board_protocol(board, platform_dir) == "nrfutil" and not args.no_bootcheck:
            check = bootcheck(session, board, port, hwids, args.bootcheck_wait)
            bootchecks.append(check)
            if check.get("bootloader_ports") and not check.get("bootloader_port"):
                session.skip("%s uploads: after at+boot, more than one new port has its USB ids" % board)
                continue
            port = check.get("bootloader_port") or port
        record = upload_check(session, pio, flash_project, board, port, hwids, autodetect=False)
        uploads.append(record)
        port = record["port_after"] or port
        if record["ok"]:
            flashed.append((board, port))
        candidates = matching_ports(list_ports(), hwids)
        if len(candidates) == 1:
            uploads.append(upload_check(session, pio, flash_project, board, port, hwids, autodetect=True))
        else:
            session.skip("%s upload without upload_port: %d ports have its USB ids, so PlatformIO "
                         "would have to guess (connect it alone to test this)" % (board, len(candidates)))
    session.data["bootchecks"] = bootchecks
    session.data["uploads"] = uploads

    if args.occupied:
        if not IS_WINDOWS:
            session.skip("occupied-port check: only Windows gives a serial port a single owner")
        elif not flashed:
            session.skip("occupied-port check: no board took an upload")
        else:
            board, port = flashed[0]
            session.data["occupied"] = occupied_check(session, pio, flash_project, board, port)
    return session.finish(args.copy_to)


# --- Report ------------------------------------------------------------------------------------

def _cell(value):
    if value is True:
        return "yes"
    if value is False:
        return "no"
    if value is None or value == "":
        return "-"
    return str(value).replace("|", "\\|").replace("\n", " ")


def _table(headers, rows):
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    for row in rows:
        lines.append("| " + " | ".join(_cell(v) for v in row) + " |")
    return lines


def _duration(seconds):
    seconds = int(seconds or 0)
    if seconds < 60:
        return "%d s" % seconds
    return "%d min %02d s" % (seconds // 60, seconds % 60)


def _link(path):
    return "[log](%s)" % path if path else "-"


def render_report(data):
    out = []
    facts = data.get("facts") or {}
    out += ["# RUI3 hardware session: %s" % facts.get("System", "?"), ""]
    out += ["`%s`, started %s, took %s." % (data.get("command"), data.get("started"),
                                            _duration(data.get("seconds"))), ""]
    failures = data.get("failures") or []
    if failures:
        out += ["**%d check(s) failed:**" % len(failures), ""] + ["- %s" % f for f in failures] + [""]
    else:
        out += ["**Every check passed.**", ""]
    if data.get("skipped"):
        out += ["Skipped:", ""] + ["- %s" % s for s in data["skipped"]] + [""]

    if facts:
        out += ["## Machine", ""] + _table(["Fact", "Value"], list(facts.items())) + [""]

    pio = data.get("platformio")
    if pio:
        how = ("installed by this session in %s" % _duration(pio.get("install_seconds"))
               if pio.get("installed_by_this_session") else "already installed")
        out += ["## PlatformIO and the platform", "",
                "PlatformIO Core: %s (%s) %s" % (pio.get("version") or "**not working**", how,
                                                 _link(pio.get("install_log"))), ""]
    if data.get("platforms"):
        out += _table(["Install form", "Spec", "Result", "Version", "Time", "Log"],
                      [(p["form"], "`%s`" % p["spec"], "OK" if p["ok"] else "**FAILED**", p.get("version"),
                        _duration(p["seconds"]), _link(p["log"])) for p in data["platforms"]]) + [""]
    if data.get("builds"):
        out += ["## Builds", ""]
        out += _table(["Install form", "Example", "Environment", "Result", "Time", "Log"],
                      [(b["form"], b["example"], b["env"], "SUCCESS" if b["ok"] else "**FAILED**",
                        _duration(b["seconds"]), _link(b["log"])) for b in data["builds"]]) + [""]

    if "ports" in data:
        usb = [p for p in data["ports"] if p["vid_pid"]]
        out += ["## Serial ports", ""]
        if usb:
            out += _table(["Port", "VID:PID", "Serial number", "Description", "Driver"],
                          [(p["device"], p["vid_pid"], p["serial_number"], p["description"],
                            driver_hint(p["device"], "darwin" if facts.get("System", "").startswith("macOS")
                                        else "")) for p in usb])
        else:
            out += ["No USB serial ports."]
        others = len(data["ports"]) - len(usb)
        if others:
            out += ["", "%d other serial port(s) without USB ids are not listed." % others]
        out += [""]
        pnp = data.get("pnputil")
        if pnp:
            out += _pnputil_lines(pnp)

    if data.get("boards"):
        out += ["## Boards", ""]
        out += _table(["Board", "Port", "How it was found", "AT+VER", "AT+BUILDTIME"],
                      [(b["board"], b["port"], b["reason"], b["version"], b["buildtime"])
                       for b in data["boards"]]) + [""]

    for check in data.get("bootchecks") or []:
        out += ["## %s: ports around at+boot" % check["board"].upper(), ""]
        out += ["%s" % (check.get("summary") or check.get("error")), ""]
        if check.get("events"):
            out += _table(["Time", "Change", "Port", "VID:PID", "Serial number"],
                          [("%.2f s" % e["t"], e["change"], e["device"], e["vid_pid"], e["serial_number"])
                           for e in check["events"]]) + [""]
        for key, label in (("pnputil_before", "Before at+boot"), ("pnputil_after", "After at+boot")):
            if check.get(key):
                out += ["%s:" % label, ""] + _pnputil_lines(check[key])

    if data.get("uploads"):
        out += ["## Uploads", ""]
        out += _table(["Board", "upload_port", "Port", "Auto-detected", "Result", "Expected AT+BUILDTIME",
                       "Reported after", "Port after", "Time", "Log"],
                      [(u["board"], "set" if u["mode"] == "upload_port" else "not set", u["port"],
                        u.get("auto_detected"), "OK" if u["ok"] else "**FAILED** (exit %s)" % u["exit"],
                        u["expected"], u["reported"] or u.get("error"), u["port_after"],
                        _duration(u["seconds"]), _link(u["log"])) for u in data["uploads"]]) + [""]
        if any(u.get("fixed_time") is False for u in data["uploads"]):
            out += ["The installed platform stamped the local time of each build, not SOURCE_DATE_EPOCH, "
                    "as releases without SOURCE_DATE_EPOCH support (v4.3.0) do. The expected values are "
                    "read from each build's version.c.", ""]

    occupied = data.get("occupied")
    if occupied:
        out += ["## Upload while the port is held open", "",
                "%s on %s: exit %s after %s %s. AT+BUILDTIME afterwards: %s." % (
                    occupied["board"], occupied["port"], occupied.get("exit"),
                    _duration(occupied.get("seconds")), _link(occupied.get("log")),
                    occupied.get("buildtime_after")), ""]
        if occupied.get("last_lines"):
            out += ["```"] + occupied["last_lines"] + ["```", ""]

    if data.get("uploads") is not None or data.get("builds"):
        out += _manual_checks(facts.get("System", ""))
    return "\n".join(out).rstrip() + "\n"


def _pnputil_lines(pnp):
    rows = [(d.get("Instance ID"), d.get("Device Description"), d.get("Manufacturer Name"),
             d.get("Driver Name"), d.get("Status")) for d in pnp.get("devices") or []]
    if not rows:
        return ["pnputil: no ports listed %s" % _link(pnp.get("log")), ""]
    return (_table(["Instance ID", "Description", "Manufacturer", "Driver", "Status"], rows)
            + ["", "pnputil %s" % _link(pnp.get("log")), ""])


def _manual_checks(system):
    lines = []
    if system.startswith(("Windows", "macOS")):
        lines += [
            "- [ ] VS Code with the PlatformIO IDE: open the system-info project from the work folder "
            "and select an environment",
            "- [ ] The build ends with SUCCESS",
            "- [ ] Upload: the port is detected and the upload completes",
            "- [ ] The serial monitor opens and shows the board's output",
            "- [ ] Go to definition works on `#include \"Arduino.h\"` and on a BSP header",
            "- [ ] A second USB serial adapter plugged in during the RAK4631's bootloader wait is not "
            "chosen: the upload finds the RAK4631 or stops with the port list",
        ]
    if system.startswith("Windows"):
        lines += ["- [ ] An upload with the serial monitor open stops with a clear message within a few "
                  "seconds, or the IDE closes the monitor first"]
    if system.startswith("macOS"):
        lines += ["- [ ] The CH340 driver in use (see the Driver column above), and whether WCH's driver "
                  "is installed"]
    if not lines:
        return []
    return ["## By hand", "", "Tick each one and add what was seen.", ""] + lines + [""]


# --- Entry point --------------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--work", help="work folder (default: <Documents>/PlatformIO/Projects/rui3-hwtest)")
    common.add_argument("--out", help="report folder (default: <work>/reports/<command>-<time>)")
    common.add_argument("--copy-to", metavar="DIR", help="also copy the report folder into DIR")
    boards = argparse.ArgumentParser(add_help=False)
    boards.add_argument("--boards", type=lambda v: [b for b in v.split(",") if b],
                        default=list(DEFAULT_BOARDS), help="comma-separated (default: %(default)s)")
    boards.add_argument("--port", action="append", metavar="BOARD=PORT",
                        help="the port of a board, when it cannot be found by itself (repeatable)")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("facts", parents=[common], help="record this machine")
    sub.add_parser("ports", parents=[common, boards], help="list serial ports and ask each board what it runs")
    boot = sub.add_parser("bootcheck", parents=[common], help="record the ports before and after at+boot")
    boot.add_argument("--board", default="rak4631")
    boot.add_argument("--port", help="the board's port (default: found from its USB ids)")
    boot.add_argument("--wait", type=float, default=15.0, help="seconds to watch the ports (default: 15)")
    sess = sub.add_parser("session", parents=[common, boards],
                          help="install, build, find the boards; with --flash, upload and check")
    what = sess.add_mutually_exclusive_group()
    what.add_argument("--ref", help="tag or branch to install (default: v<version> from platform.json nearby)")
    what.add_argument("--platform", help="any platform spec instead, e.g. symlink:///path/to/checkout")
    sess.add_argument("--form", choices=("auto", "archive", "git", "both"), default="auto",
                      help="install from the archive URL, the Git URL, or both (default: as the README "
                           "shows this OS)")
    sess.add_argument("--repo", default=REPO, help="GitHub repository (default: %(default)s)")
    sess.add_argument("--platformio-version", help="install this PlatformIO Core version (default: the "
                                                   "installer's)")
    sess.add_argument("--examples", type=lambda v: [e for e in v.split(",") if e], default=list(EXAMPLES),
                      help="comma-separated (default: %(default)s)")
    sess.add_argument("--skip-build", action="store_true", help="install and create the projects, build nothing")
    sess.add_argument("--flash", action="store_true",
                      help="upload to every board found; this replaces the firmware on them")
    sess.add_argument("--occupied", action="store_true",
                      help="also upload once while the port is held open (Windows)")
    sess.add_argument("--no-bootcheck", action="store_true", help="skip the at+boot port check on nRF52 boards")
    sess.add_argument("--bootcheck-wait", type=float, default=15.0)
    return parser


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    args = build_parser().parse_args(argv)
    if not args.command:
        build_parser().print_help()
        return 2
    if args.command in SERIAL_COMMANDS and not have_serial():
        core = core_dir()
        python = pio_paths(core)[0]
        env = dict(os.environ)
        if not os.path.isfile(python):
            if args.command != "session":
                raise SystemExit("pyserial is missing: run `session` first (it installs PlatformIO), "
                                 "or run this with PlatformIO's Python")
            env[BOOTSTRAP_ENV] = json.dumps(bootstrap_platformio(args.work or default_work_dir(), core))
        if os.path.abspath(sys.executable) == os.path.abspath(python):
            raise SystemExit("PlatformIO's Python has no pyserial; reinstall PlatformIO Core")
        return subprocess.call([python, os.path.abspath(__file__)] + list(argv), env=env)
    commands = {"facts": cmd_facts, "ports": cmd_ports, "bootcheck": cmd_bootcheck, "session": cmd_session}
    return commands[args.command](args, argv)


if __name__ == "__main__":
    sys.exit(main())

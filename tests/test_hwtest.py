"""
Tests for tools/hwtest.py, the hardware session runner. Nothing here touches a
serial port or the network: boards are fakes that answer AT commands, and
PlatformIO's install folders are built in a temporary folder.

    python -m unittest discover -s tests
"""

import collections
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import ssl
import time
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import hwtest  # noqa: E402


class FakeBoard(object):
    """A serial port whose device answers AT commands from a table."""

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.written = bytearray()
        self.pending = bytearray()
        self._line = bytearray()
        self.closed = False

    def write(self, data):
        self.written += data
        self._line += data
        while b"\r\n" in self._line:
            line, _, rest = bytes(self._line).partition(b"\r\n")
            self._line = bytearray(rest)
            if line in self.answers:
                self.pending += self.answers[line]

    @property
    def in_waiting(self):
        return len(self.pending)

    def read(self, size=1):
        if not self.pending:
            time.sleep(0.01)
            return b""
        data = bytes(self.pending[:size])
        del self.pending[:size]
        return data

    def reset_input_buffer(self):
        self.pending = bytearray()

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def port(device, vid_pid="", serial=""):
    return collections.OrderedDict([("device", device), ("vid_pid", vid_pid), ("serial_number", serial),
                                    ("description", ""), ("manufacturer", ""), ("location", "")])


CH340 = "1A86:7523"
NRF52 = "1915:521F"


class SpecTests(unittest.TestCase):
    def test_archive_url_for_a_tag_and_a_branch(self):
        self.assertEqual(hwtest.spec_url("archive", "v4.3.0"),
                         "https://github.com/RAKWireless/platform-rakwireless-rui3/archive/refs/tags/v4.3.0.zip")
        self.assertEqual(hwtest.spec_url("archive", "test/windows", "me/fork"),
                         "https://github.com/me/fork/archive/refs/heads/test/windows.zip")

    def test_git_url(self):
        self.assertEqual(hwtest.spec_url("git", "v4.3.1-rc1"),
                         "https://github.com/RAKWireless/platform-rakwireless-rui3.git#v4.3.1-rc1")
        with self.assertRaises(ValueError):
            hwtest.spec_url("zip", "v4.3.0")

    def test_install_forms(self):
        self.assertEqual(hwtest.install_forms("auto", git_present=False, windows=True), ["archive"])
        self.assertEqual(hwtest.install_forms("auto", git_present=True, windows=True), ["archive", "git"])
        self.assertEqual(hwtest.install_forms("auto", git_present=True, windows=False), ["git"])
        self.assertEqual(hwtest.install_forms("both", git_present=False, windows=False), ["archive", "git"])
        self.assertEqual(hwtest.install_forms("archive", git_present=True, windows=False), ["archive"])

    def test_pio_paths(self):
        self.assertEqual(hwtest.pio_paths("C", windows=True),
                         (os.path.join("C", "penv", "Scripts", "python.exe"),
                          os.path.join("C", "penv", "Scripts", "pio.exe")))
        self.assertEqual(hwtest.pio_paths("C", windows=False)[1], os.path.join("C", "penv", "bin", "pio"))

    def test_expected_buildtime_is_utc(self):
        self.assertEqual(hwtest.expected_buildtime(1795629369), "20261125-175609")


class FolderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def write(self, rel, text, newline=None):
        path = os.path.join(self.tmp, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline=newline) as f:
            f.write(text)
        return path

    def test_default_ref_from_platform_json_one_folder_up(self):
        self.write("platform.json", json.dumps({"version": "4.3.0"}))
        script = self.write("tools/hwtest.py", "")
        self.assertEqual(hwtest.default_ref(script), "v4.3.0")
        self.assertIsNone(hwtest.default_ref(os.path.join(tempfile.gettempdir(), "nowhere", "x.py")))

    def test_rewrite_platform_keeps_line_endings_and_other_keys(self):
        ini = "[env:rak3172]\r\nplatform = rakwireless-rui3\r\nplatform_packages = x\r\nboard = rak3172\r\n"
        out = hwtest.rewrite_platform(ini, "https://example.com/p.zip")
        self.assertEqual(out, "[env:rak3172]\r\nplatform = https://example.com/p.zip\r\n"
                              "platform_packages = x\r\nboard = rak3172\r\n")

    def test_make_project_and_envs(self):
        self.write("platform/examples/system-info/platformio.ini",
                   "[env:rak3172]\nplatform = rakwireless-rui3\n\n[env:rak4631]\nplatform = rakwireless-rui3\n")
        self.write("platform/examples/system-info/src/main.cpp", "int x;\n")
        self.write("platform/examples/system-info/.pio/build/stale", "")
        dest = hwtest.make_project(os.path.join(self.tmp, "platform"), "system-info", "SPEC",
                                   os.path.join(self.tmp, "work", "git", "system-info"))
        self.assertEqual(hwtest.project_envs(dest), ["rak3172", "rak4631"])
        self.assertFalse(os.path.exists(os.path.join(dest, ".pio")))
        with open(os.path.join(dest, "platformio.ini"), encoding="utf-8") as f:
            self.assertEqual(f.read().count("platform = SPEC"), 2)

    def test_find_platform_dir(self):
        core = os.path.join(self.tmp, "core")
        spec = "https://github.com/RAKWireless/platform-rakwireless-rui3.git#v4.3.0"
        self.write("core/platforms/rakwireless-rui3/.piopm",
                   json.dumps({"spec": {"uri": "https://example.com/other.zip"}}))
        self.write("core/platforms/rakwireless-rui3@src-abc/.piopm", json.dumps({"spec": {"uri": "git+" + spec}}))
        self.write("core/platforms/espressif32/.piopm", json.dumps({"spec": {"uri": spec}}))
        self.assertEqual(hwtest.find_platform_dir(core, spec),
                         os.path.join(core, "platforms", "rakwireless-rui3@src-abc"))
        self.assertEqual(hwtest.find_platform_dir(core, "symlink:///work/checkout"), "/work/checkout")
        self.assertEqual(hwtest.find_platform_dir(core, self.tmp), self.tmp)

    def test_find_platform_dir_falls_back_to_the_newest_copy(self):
        core = os.path.join(self.tmp, "core")
        old = os.path.dirname(self.write("core/platforms/rakwireless-rui3/platform.json", "{}"))
        new = os.path.dirname(self.write("core/platforms/rakwireless-rui3@src-1/platform.json", "{}"))
        os.utime(old, (1, 1))
        self.assertEqual(hwtest.find_platform_dir(core, "https://example.com/p.zip"), new)
        self.assertIsNone(hwtest.find_platform_dir(os.path.join(self.tmp, "empty"), "x"))

    def test_board_hwids_and_protocol_from_the_installed_platform(self):
        self.write("platform/boards/rak3172.json",
                   json.dumps({"build": {"hwids": [["0x0483", "0x5740"]]}, "upload": {"protocol": "ymodem"}}))
        pdir = os.path.join(self.tmp, "platform")
        self.assertEqual(hwtest.board_hwids("rak3172", pdir), [(0x0483, 0x5740)])
        self.assertEqual(hwtest.board_hwids("rak4631", pdir), [(0x1915, 0x521F)])
        self.assertEqual(hwtest.board_protocol("rak4631", None), "nrfutil")
        self.assertIsNone(hwtest.board_protocol("rak9999", None))


class MaskTests(unittest.TestCase):
    def test_home_and_user_are_masked(self):
        mask = hwtest.make_masker(user="Jane Doe", home="C:\\Users\\Jane Doe")
        self.assertEqual(mask("C:\\Users\\Jane Doe\\.platformio and C:/Users/Jane Doe/x, by Jane Doe"),
                         "~\\.platformio and ~/x, by <user>")

    def test_user_name_is_masked_as_a_whole_word_only(self):
        mask = hwtest.make_masker(user="rak", home="C:\\Users\\rak")
        self.assertEqual(mask("C:\\Users\\rak\\x\\platform-rakwireless-rui3, rak4631, user rak, (rak)"),
                         "~\\x\\platform-rakwireless-rui3, rak4631, user <user>, (<user>)")

    def test_short_user_names_are_left(self):
        mask = hwtest.make_masker(user="me", home="/home/me")
        self.assertEqual(mask("/home/me/x, me and some"), "~/x, me and some")

    def test_mask_data_walks_containers(self):
        mask = hwtest.make_masker(user="alice", home="/home/alice")
        data = {"a": ["/home/alice/x", 3, True], "b": {"c": "alice"}}
        self.assertEqual(hwtest.mask_data(data, mask), {"a": ["~/x", 3, True], "b": {"c": "<user>"}})


class PortTests(unittest.TestCase):
    def test_parse_pnputil(self):
        text = ("Microsoft PnP Utility\r\n\r\n"
                "Instance ID:                USB\\VID_1A86&PID_7523\\5&2e3b1a7c&0&3\r\n"
                "Device Description:         USB-SERIAL CH340 (COM3)\r\n"
                "Class Name:                 Ports\r\n"
                "Status:                     Started\r\n"
                "Driver Name:                oem5.inf\r\n\r\n"
                "Instance ID:                USB\\VID_1915&PID_521F&MI_00\\6&1&0&0000\r\n"
                "Device Description:         USB Serial Device (COM5)\r\n")
        devices = hwtest.parse_pnputil(text)
        self.assertEqual(len(devices), 2)
        self.assertEqual(devices[0]["Instance ID"], "USB\\VID_1A86&PID_7523\\5&2e3b1a7c&0&3")
        self.assertEqual(devices[0]["Driver Name"], "oem5.inf")
        self.assertEqual(devices[1]["Device Description"], "USB Serial Device (COM5)")

    def test_parse_pnputil_in_another_language(self):
        # A Spanish Windows 10 22H2: the labels are translated, the field order
        # is not. The second device has a problem, listed before its driver.
        text = ("Utilidad PnP de Microsoft\r\n\r\n"
                "Id. de instancia:                ACPI\\PNP0501\\1\r\n"
                "Descripci\u00f3n del dispositivo:         Puerto de comunicaciones (COM1)\r\n"
                "Nombre de clase:                 Ports\r\n"
                "GUID de clase:                 {4d36e978-e325-11ce-bfc1-08002be10318}\r\n"
                "Nombre del fabricante:          (Tipos de puerto est\u00e1ndar)\r\n"
                "Estado:                     Iniciado\r\n"
                "Nombre del controlador:          msports.inf\r\n\r\n"
                "Id. de instancia:                USB\\VID_1A86&PID_7523\\5&2e3b1a7c&0&3\r\n"
                "Descripci\u00f3n del dispositivo:         USB-SERIAL CH340\r\n"
                "Nombre de clase:                 Ports\r\n"
                "GUID de clase:                 {4d36e978-e325-11ce-bfc1-08002be10318}\r\n"
                "Nombre del fabricante:          wch.cn\r\n"
                "Estado:                     Problema\r\n"
                "C\u00f3digo de problema:                28 (0x1C) [CM_PROB_FAILED_INSTALL]\r\n")
        devices = hwtest.parse_pnputil(text)
        self.assertEqual([d["Instance ID"] for d in devices],
                         ["ACPI\\PNP0501\\1", "USB\\VID_1A86&PID_7523\\5&2e3b1a7c&0&3"])
        self.assertEqual(devices[0]["Device Description"], "Puerto de comunicaciones (COM1)")
        self.assertEqual(devices[0]["Manufacturer Name"], "(Tipos de puerto est\u00e1ndar)")
        self.assertEqual(devices[0]["Status"], "Iniciado")
        self.assertEqual(devices[0]["Driver Name"], "msports.inf")
        self.assertEqual(devices[1]["Status"], "Problema")
        self.assertNotIn("Driver Name", devices[1])
        self.assertEqual(devices[1]["C\u00f3digo de problema"], "28 (0x1C) [CM_PROB_FAILED_INSTALL]")
        report = "\n".join(hwtest._pnputil_lines({"devices": devices, "log": "logs/p.log"}))
        self.assertIn("| ACPI\\PNP0501\\1 | Puerto de comunicaciones (COM1) |", report)

    def test_diff_and_match(self):
        before = [port("COM3", CH340), port("COM5", NRF52, "A")]
        after = [port("COM3", CH340), port("COM6", NRF52, "B")]
        gone, appeared = hwtest.diff_ports(before, after)
        self.assertEqual([p["device"] for p in gone], ["COM5"])
        self.assertEqual([p["device"] for p in appeared], ["COM6"])
        self.assertEqual([p["device"] for p in hwtest.matching_ports(after, [(0x1915, 0x521F)])], ["COM6"])

    def test_driver_hint(self):
        self.assertEqual(hwtest.driver_hint("/dev/cu.wchusbserial1410", "darwin"), "WCH's driver")
        self.assertEqual(hwtest.driver_hint("/dev/cu.usbserial-1410", "darwin"), "Apple's built-in driver")
        self.assertEqual(hwtest.driver_hint("/dev/cu.usbmodem14201", "darwin"), "Apple's CDC ACM driver")
        self.assertEqual(hwtest.driver_hint("COM3", "win32"), "")

    def test_port_after(self):
        listing = [[port("COM5", NRF52)]]
        lister = lambda: listing[0]  # noqa: E731
        self.assertEqual(hwtest.port_after("COM5", [(0x1915, 0x521F)], 0, lister), "COM5")
        listing[0] = [port("COM3", CH340), port("COM7", NRF52)]
        self.assertEqual(hwtest.port_after("COM5", [(0x1915, 0x521F)], 0, lister), "COM7")
        listing[0] = [port("COM3", CH340)]
        self.assertIsNone(hwtest.port_after("COM5", [(0x1915, 0x521F)], 0, lister))


class AtTests(unittest.TestCase):
    def test_at_query_ignores_the_reply_to_the_blank_line(self):
        board = FakeBoard({b"": b"AT_ERROR\r\n", b"AT+BUILDTIME=?": b"AT+BUILDTIME=20261125-175609\r\nOK\r\n"})
        value, reply = hwtest.at_query(board, b"AT+BUILDTIME=?", hwtest.BUILDTIME_RE, wait=1.0)
        self.assertEqual(value, "20261125-175609")
        self.assertNotIn(b"AT_ERROR", reply)

    def test_board_status(self):
        board = FakeBoard({b"AT+VER=?": b"AT+VER=RUI_4.3.0_RAK3172-E\r\nOK\r\n",
                           b"AT+BUILDTIME=?": b"AT+BUILDTIME=20261126-101010\r\nOK\r\n"})
        status = hwtest.board_status("COM3", 2.0, opener=lambda: board, wait=0.5)
        self.assertEqual(status["version"], "RUI_4.3.0_RAK3172-E")
        self.assertEqual(status["buildtime"], "20261126-101010")
        self.assertIsNone(status["error"])
        self.assertTrue(board.closed)

    def test_board_status_with_echo_on(self):
        # ATE on: the console repeats each query before its answer.
        board = FakeBoard({b"AT+VER=?": b"AT+VER=?\r\nAT+VER=RUI_4.3.0_RAK3172-E\r\nOK\r\n",
                           b"AT+BUILDTIME=?": b"AT+BUILDTIME=?\r\nAT+BUILDTIME=20261126-101010\r\nOK\r\n"})
        status = hwtest.board_status("COM3", 2.0, opener=lambda: board, wait=0.5)
        self.assertEqual(status["version"], "RUI_4.3.0_RAK3172-E")
        self.assertEqual(status["buildtime"], "20261126-101010")

    def test_a_silent_board(self):
        status = hwtest.board_status("COM5", 0.3, opener=lambda: FakeBoard(), wait=0.1)
        self.assertEqual(status["error"], "no AT answer")

    def test_a_port_that_cannot_be_opened(self):
        def opener():
            raise OSError("access denied")
        status = hwtest.board_status("COM5", 0.0, opener=opener)
        self.assertIn("access denied", status["error"])


class AssignTests(unittest.TestCase):
    HWIDS = {"rak3172": [(0x1A86, 0x7523)], "rak11720": [(0x1A86, 0x7523)], "rak4631": [(0x1915, 0x521F)]}

    def assign(self, boards, ports, statuses, overrides=None):
        return hwtest.assign_boards(boards, ports, statuses, self.HWIDS.get, overrides)

    def test_boards_sharing_usb_ids_are_told_apart_by_their_answer(self):
        ports = [port("COM3", CH340), port("COM4", CH340), port("COM5", NRF52)]
        statuses = {"COM3": {"version": "RUI_4.3.0_RAK11720"}, "COM4": {"version": "RUI_4.3.0_RAK3172-E"},
                    "COM5": {"version": "RUI_4.3.0_RAK4631"}}
        result = self.assign(["rak3172", "rak4631", "rak11720"], ports, statuses)
        self.assertEqual({b: p for b, (p, _) in result.items()},
                         {"rak3172": "COM4", "rak4631": "COM5", "rak11720": "COM3"})

    def test_a_silent_board_with_unique_ids_is_assumed(self):
        result = self.assign(["rak4631"], [port("COM5", NRF52)], {"COM5": {"version": None}})
        self.assertEqual(result["rak4631"][0], "COM5")
        self.assertIn("bootloader", result["rak4631"][1])

    def test_a_board_in_its_bootloader_with_unique_ids_is_assumed(self):
        # The RUI3 bootloader answers AT+VER=? with its own version.
        result = self.assign(["rak4631"], [port("COM3", NRF52)], {"COM3": {"version": "RUI_BOOT_0.7_nRF52840"}})
        self.assertEqual(result["rak4631"][0], "COM3")
        self.assertIn("bootloader", result["rak4631"][1])
        self.assertFalse(hwtest.in_application("RUI_BOOT_0.7_nRF52840"))
        self.assertTrue(hwtest.in_application("RUI_4.3.0_RAK4631"))
        self.assertFalse(hwtest.in_application(None))

    def test_a_silent_board_with_shared_ids_needs_a_port(self):
        result = self.assign(["rak3172", "rak11720"], [port("COM3", CH340)], {"COM3": {"version": None}})
        self.assertIsNone(result["rak3172"][0])
        self.assertIn("--port rak3172=PORT", result["rak3172"][1])

    def test_not_connected_and_override(self):
        result = self.assign(["rak4631", "rak3172"], [], {}, {"rak3172": "COM9"})
        self.assertEqual(result["rak4631"], (None, "not connected (no port with its USB ids)"))
        self.assertEqual(result["rak3172"], ("COM9", "given with --port"))

    def test_parse_overrides(self):
        self.assertEqual(hwtest.parse_overrides(["rak3172=COM3"]), {"rak3172": "COM3"})
        with self.assertRaises(SystemExit):
            hwtest.parse_overrides(["COM3"])


class RunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_stream_logs_the_command_and_its_output(self):
        log = os.path.join(self.tmp, "x.log")
        run = hwtest.stream([sys.executable, "-c", "print('caf\\u00e9')"], log, echo=False)
        self.assertEqual(run.code, 0)
        self.assertEqual(run.output.strip(), "caf\u00e9")
        with open(log, encoding="utf-8") as f:
            text = f.read()
        self.assertTrue(text.startswith("$ "))
        self.assertIn("[exit 0 after", text)

    def test_stream_stops_a_command_that_takes_too_long(self):
        run = hwtest.stream([sys.executable, "-c", "import time; time.sleep(30)"],
                            os.path.join(self.tmp, "slow.log"), timeout=0.5, echo=False)
        self.assertIsNone(run.code)
        self.assertLess(run.seconds, 20)

    def test_stream_stops_the_children_too(self):
        # A grandchild that keeps the output pipe open, as PlatformIO's build
        # and upload processes do, must not keep the read loop waiting.
        child = ("import subprocess, sys, time; "
                 "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); time.sleep(30)")
        run = hwtest.stream([sys.executable, "-c", child], os.path.join(self.tmp, "tree.log"),
                            timeout=1.0, echo=False)
        self.assertIsNone(run.code)
        self.assertLess(run.seconds, 15)

    def test_stream_reports_a_missing_program(self):
        run = hwtest.stream([os.path.join(self.tmp, "no-such-program")], os.path.join(self.tmp, "m.log"),
                            echo=False)
        self.assertIsNone(run.code)
        self.assertIn("cannot start", run.output)

    def test_session_writes_a_masked_report(self):
        home = os.path.expanduser("~")
        out = os.path.join(self.tmp, "report")
        session = hwtest.Session(out, ["facts"])
        session.data["facts"] = collections.OrderedDict([("System", "Test OS"), ("Home folder", home)])
        with contextlib.redirect_stdout(io.StringIO()):
            session.skip("nothing to skip")
        names = [os.path.basename(session.log_path("build rak3172")) for _ in range(2)]
        self.assertEqual(names, ["build-rak3172.log", "build-rak3172-2.log"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(session.finish(), 0)
        with open(os.path.join(out, "report.md"), encoding="utf-8") as f:
            report = f.read()
        self.assertIn("# RUI3 hardware session: Test OS", report)
        self.assertIn("**Every check passed.**", report)
        self.assertIn("- nothing to skip", report)
        if len(home) > 1:
            self.assertNotIn(home, report)
        with open(os.path.join(out, "session.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["facts"]["System"], "Test OS")

    def test_session_with_a_failure_returns_1(self):
        session = hwtest.Session(os.path.join(self.tmp, "r"), ["session"])
        with contextlib.redirect_stdout(io.StringIO()):
            session.fail("something")
            self.assertEqual(session.finish(), 1)

    def test_main_without_a_command(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hwtest.main([]), 2)

    def test_the_standard_platform_module_is_not_imported(self):
        # From the repository root, `import platform` finds the platform's own
        # platform.py, which needs PlatformIO.
        with open(hwtest.__file__, encoding="utf-8") as f:
            self.assertNotRegex(f.read(), r"(?m)^\s*(import platform\b|from platform import)")


class DownloadTests(unittest.TestCase):
    def failing_urlopen(self, *args, **kwargs):
        raise urllib.error.URLError(ssl.SSLCertVerificationError("unable to get local issuer certificate"))

    def test_windows_falls_back_to_powershell_on_a_missing_root(self):
        calls = []
        with mock.patch.object(hwtest, "IS_WINDOWS", True), \
                mock.patch.object(hwtest.urllib.request, "urlopen", self.failing_urlopen), \
                mock.patch.object(hwtest, "_echo", lambda text: None):
            hwtest.download("https://example.com/it's.py", "C:\\tmp\\x.py",
                            runner=lambda cmd, **kw: calls.append(cmd))
        self.assertEqual(calls[0][:3], ["powershell", "-NoProfile", "-Command"])
        self.assertIn("-Uri 'https://example.com/it''s.py' -OutFile 'C:\\tmp\\x.py'", calls[0][3])

    def test_other_systems_and_errors_are_raised(self):
        with mock.patch.object(hwtest, "IS_WINDOWS", False), \
                mock.patch.object(hwtest.urllib.request, "urlopen", self.failing_urlopen):
            with self.assertRaises(urllib.error.URLError):
                hwtest.download("https://example.com/x", os.devnull, runner=None)

        def refused(*args, **kwargs):
            raise urllib.error.URLError(ConnectionRefusedError())
        with mock.patch.object(hwtest, "IS_WINDOWS", True), \
                mock.patch.object(hwtest.urllib.request, "urlopen", refused):
            with self.assertRaises(urllib.error.URLError):
                hwtest.download("https://example.com/x", os.devnull, runner=None)


class CheckTests(unittest.TestCase):
    """bootcheck, upload_check and occupied_check, with the ports, the serial
    port and PlatformIO replaced by fakes."""

    HWIDS = [(0x1915, 0x521F)]

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.session = hwtest.Session(os.path.join(self.tmp, "report"), ["session"])
        self.patches = [mock.patch.object(hwtest, "IS_WINDOWS", False),
                        mock.patch.object(hwtest, "_echo", lambda text: None)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.tmp)

    def bootcheck(self, before, after, own="COM5"):
        listings = [before]

        def lister():
            listing = listings.pop(0) if listings else after
            return listing

        with mock.patch.object(hwtest, "list_ports", lister), \
                mock.patch.object(hwtest, "open_serial", lambda *a, **k: FakeBoard()):
            # The watch starts after at+boot's half-second pause, so wait must be longer.
            return hwtest.bootcheck(self.session, "rak4631", own, self.HWIDS, wait=0.8)

    def test_bootloader_on_the_same_port(self):
        check = self.bootcheck([port("COM5", NRF52, "A")], [port("COM5", NRF52, "A")])
        self.assertEqual(check["bootloader_port"], "COM5")
        self.assertIn("same name", check["summary"])
        self.assertEqual(self.session.failures, [])

    def test_bootloader_on_a_new_port_beside_another_board(self):
        other = port("COM9", NRF52, "B")
        check = self.bootcheck([port("COM5", NRF52, "A"), other], [other, port("COM7", NRF52, "A")])
        self.assertEqual(check["bootloader_port"], "COM7")
        self.assertEqual(check["bootloader_ports"], ["COM7"])

    def test_another_boards_port_is_never_taken(self):
        other = port("COM9", NRF52, "B")
        check = self.bootcheck([port("COM5", NRF52, "A"), other], [other])
        self.assertIsNone(check["bootloader_port"])
        self.assertEqual(check["bootloader_ports"], [])
        self.assertEqual(self.session.failures, ["rak4631: no bootloader port after at+boot"])

    def test_two_new_ports_are_ambiguous(self):
        check = self.bootcheck([port("COM5", NRF52, "A")], [port("COM7", NRF52, "A"), port("COM8", NRF52, "C")])
        self.assertIsNone(check["bootloader_port"])
        self.assertEqual(check["bootloader_ports"], ["COM7", "COM8"])
        self.assertIn("which one is this board's bootloader is unknown", check["summary"])

    def upload(self, stamp, reported, code=0):
        """upload_check with a fake PlatformIO that stamps version.c with
        stamp(epoch) (None: writes nothing) and a board that then reports
        `reported`."""
        project = os.path.join(self.tmp, "project")
        version_c = hwtest.version_c_path(project, "rak3172")
        os.makedirs(os.path.dirname(version_c), exist_ok=True)
        with open(version_c, "w") as f:
            f.write('#define BUILD_DATE "20200101"\n#define BUILD_TIME "000000"\n')
        seen = {}

        def run(cmd, name, env=None, timeout=None):
            seen["epoch"] = int(env["SOURCE_DATE_EPOCH"])
            value = stamp(seen["epoch"]) if stamp else None
            if value:
                date, _, clock = value.partition("-")
                with open(version_c, "w") as f:
                    f.write('#include "x.h"\n#define BUILD_DATE "%s"\n#define  BUILD_TIME  "%s"\n' % (date, clock))
            log = os.path.join(self.tmp, "u.log")
            open(log, "w").close()
            return hwtest.Run(code, "", 1.0, log)

        self.session.run = run
        board = {}
        with mock.patch.object(hwtest, "port_after", lambda p, h, *a: p), \
                mock.patch.object(hwtest, "board_status",
                                  lambda p, s=15.0, **k: {"buildtime": reported(seen["epoch"]), "error": None}):
            board["record"] = hwtest.upload_check(self.session, "pio", project, "rak3172", "COM3",
                                                  [(0x1A86, 0x7523)], autodetect=False)
        return board["record"]

    def test_upload_with_source_date_epoch(self):
        record = self.upload(hwtest.expected_buildtime, hwtest.expected_buildtime)
        self.assertTrue(record["ok"])
        self.assertTrue(record["fixed_time"])
        self.assertEqual(self.session.failures, [])

    def test_upload_with_a_platform_that_stamps_local_time(self):
        # v4.3.0 ignores SOURCE_DATE_EPOCH: the expected value is what it stamped.
        record = self.upload(lambda epoch: "20261130-171500", lambda epoch: "20261130-171500")
        self.assertTrue(record["ok"])
        self.assertIs(record["fixed_time"], False)
        self.assertEqual(record["expected"], "20261130-171500")
        report = hwtest.render_report({"uploads": [dict(record, auto_detected=None)]})
        self.assertIn("stamped the local time of each build", report)

    def test_upload_reporting_the_old_build_fails(self):
        record = self.upload(lambda epoch: "20261130-171500", lambda epoch: "20261130-160000")
        self.assertFalse(record["ok"])
        self.assertEqual(len(self.session.failures), 1)

    def test_a_stale_version_c_is_not_taken_for_this_build(self):
        # The build stopped before stamping: the stamp from an earlier build
        # (20200101-000000) must not count, even if the board reports it.
        record = self.upload(None, lambda epoch: "20200101-000000")
        self.assertFalse(record["ok"])
        self.assertIsNone(record["expected"])

    def occupied(self, code, output):
        def run(cmd, name, env=None, timeout=None):
            log = os.path.join(self.tmp, "o.log")
            open(log, "w").close()
            return hwtest.Run(code, output, 2.0, log)

        self.session.run = run
        with mock.patch.object(hwtest, "open_serial", lambda *a, **k: FakeBoard()), \
                mock.patch.object(hwtest, "board_status", lambda p, s=15.0, **k: {"buildtime": None}):
            return hwtest.occupied_check(self.session, "pio", self.tmp, "rak3172", "COM3")

    def test_occupied_port_refused(self):
        record = self.occupied(1, "Uploading\nError: serial error on COM3: could not open port 'COM3': "
                                  "PermissionError(13, 'Access is denied.')\n")
        self.assertTrue(record["refused_on_port"])
        self.assertEqual(self.session.failures, [])

    def test_occupied_port_upload_succeeded(self):
        self.occupied(0, "Uploading\nDone\n")
        self.assertIn("succeeded although COM3 was held open", self.session.failures[0])

    def test_occupied_port_timeout_or_no_start(self):
        self.occupied(None, "cannot start: no pio")
        self.assertIn("did not finish", self.session.failures[0])

    def test_occupied_port_build_error(self):
        self.occupied(1, "src/main.cpp:3: error: expected ';'\n*** [firmware.elf] Error 1\n")
        self.assertIn("without an error about the port", self.session.failures[0])


class VersionStampTests(unittest.TestCase):
    def test_stamped_buildtime(self):
        tmp = tempfile.mkdtemp()
        try:
            path = os.path.join(tmp, "version.c")
            self.assertIsNone(hwtest.stamped_buildtime(path))
            with open(path, "w") as f:
                f.write('#define BUILD_DATE "20261130"\n#define BUILD_TIME "101500"\n'
                        'const char *build_date = {BUILD_DATE};\n')
            self.assertEqual(hwtest.stamped_buildtime(path), "20261130-101500")
            with open(path, "w") as f:
                f.write('#define BUILD_DATE ""\n')
            self.assertIsNone(hwtest.stamped_buildtime(path))
        finally:
            shutil.rmtree(tmp)

    def test_version_c_path(self):
        self.assertEqual(hwtest.version_c_path("p", "rak3172"),
                         os.path.join("p", ".pio", "build", "rak3172", "FrameworkRUI3Version", "version.c"))


class ReportTests(unittest.TestCase):
    def test_full_report(self):
        data = {
            "command": "hwtest.py session --flash", "started": "2026-11-26 12:00:00 UTC", "seconds": 754,
            "failures": ["rak11720 upload (upload_port): exit 1, reported None, expected 20261126-120500"],
            "skipped": ["rak3172 upload without upload_port: 2 ports have its USB ids"],
            "facts": collections.OrderedDict([("System", "Windows 11 Pro 24H2 (build 26100.1)"),
                                              ("LongPathsEnabled", False)]),
            "platformio": {"version": "PlatformIO Core, version 6.1.19", "installed_by_this_session": True,
                           "install_seconds": 70, "install_log": "logs/install-platformio.log"},
            "platforms": [{"form": "archive", "spec": "https://x/v4.3.0.zip", "ok": True, "version": "4.3.0",
                           "seconds": 40, "log": "logs/install-platform-archive.log"}],
            "builds": [{"form": "archive", "example": "system-info", "env": "rak3172", "ok": False,
                        "seconds": 95, "log": "logs/b.log"}],
            "ports": [port("COM3", CH340), port("COM1")],
            "pnputil": {"log": "logs/pnputil-ports.log",
                        "devices": [{"Instance ID": "USB\\VID_1A86&PID_7523\\5&1", "Status": "Started"}]},
            "boards": [{"board": "rak3172", "port": "COM3", "reason": "answers AT+VER=? as this board",
                        "version": "RUI_4.3.0_RAK3172-E", "buildtime": "20261125-175609"}],
            "bootchecks": [{"board": "rak4631", "port": "COM5", "summary": "COM5 (application) -> COM5 "
                            "(bootloader): same name; serial number the same (X)",
                            "events": [{"t": 1.2, "change": "gone", "device": "COM5", "vid_pid": NRF52,
                                        "serial_number": "X"}]}],
            "uploads": [{"board": "rak3172", "mode": "upload_port", "port": "COM3", "auto_detected": None,
                         "ok": True, "exit": 0, "expected": "20261126-120000", "reported": "20261126-120000",
                         "port_after": "COM3", "seconds": 61.0, "log": "logs/u.log"}],
            "occupied": {"board": "rak3172", "port": "COM3", "exit": 1, "seconds": 3.2, "log": "logs/o.log",
                         "buildtime_after": "20261126-120000", "last_lines": ["Error: cannot open COM3"]},
        }
        report = hwtest.render_report(data)
        for expected in ("# RUI3 hardware session: Windows 11 Pro 24H2", "**1 check(s) failed:**",
                         "took 12 min 34 s", "| LongPathsEnabled | no |", "installed by this session in 1 min 10 s",
                         "| system-info | rak3172 | **FAILED** |", "| COM3 | 1A86:7523 |",
                         "1 other serial port(s) without USB ids", "USB\\VID_1A86&PID_7523\\5&1",
                         "## RAK4631: ports around at+boot", "| 1.20 s | gone | COM5 |",
                         "| rak3172 | set | COM3 | - | OK | 20261126-120000 |", "Error: cannot open COM3",
                         "## By hand", "serial monitor open"):
            self.assertIn(expected, report)

    def test_facts_only_report_has_no_checklist(self):
        report = hwtest.render_report({"command": "hwtest.py facts", "started": "x", "seconds": 1,
                                       "facts": {"System": "macOS 15.7 (24G222)"}})
        self.assertNotIn("## By hand", report)
        self.assertIn("**Every check passed.**", report)


if __name__ == "__main__":
    unittest.main()

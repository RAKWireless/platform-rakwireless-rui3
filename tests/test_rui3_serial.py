"""
Tests for builder/rui3_serial.py.

The error messages are checked against the exceptions pyserial raises on
Windows (one message quoting the Windows error, in the system's language) and
on POSIX (an errno). The retries run against in-memory ports, which refuse a
second open as Windows does.

    python -m unittest discover -s tests
"""

import errno
import os
import sys
import threading
import time
import unittest
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(TESTS_DIR), "builder"))
sys.path.insert(0, TESTS_DIR)
import fakeserial  # noqa: E402
import rui3_serial  # noqa: E402

try:
    import serial
    HAVE_SERIAL = True
except ImportError:
    HAVE_SERIAL = False

# As shipped: OpenPortTest shortens it.
ACCESS_GRACE = rui3_serial.ACCESS_GRACE

IN_USE = ("COM5 could not be opened: another program, such as a serial monitor, may be holding "
          "it. Close it and try again. (%s)")


def windows_error(text):
    """What pyserial raises on Windows: a single message, so no errno."""
    return serial.SerialException(text)


def posix_error(code, port="/dev/ttyACM0"):
    """What pyserial raises on POSIX when os.open() fails."""
    return serial.SerialException(code, "could not open port %s: [Errno %d] %s: %r"
                                  % (port, code, os.strerror(code), port))


@unittest.skipUnless(HAVE_SERIAL, "needs pyserial")
class OpenErrorTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("serial.tools.list_ports.comports", lambda: [
            fakeserial.port_info("COM4", 0x1A86, 0x7523), fakeserial.port_info("COM3", 0x1915, 0x521F),
            fakeserial.port_info("COM1")])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_windows_access_denied(self):
        for text in (
                "could not open port 'COM5': PermissionError(13, 'Access is denied.', None, 5)",
                # Another language: the Windows error code still says it.
                "could not open port 'COM5': PermissionError(13, 'Acceso denegado.', None, 5)",
                # A USB serial device that is not ready yet.
                "could not open port 'COM5': PermissionError(13, 'A device attached to the system "
                "is not functioning.', None, 31)",
                "Cannot configure port, something went wrong. Original message: "
                "PermissionError(13, 'A device attached to the system is not functioning.', None, 31)"):
            exc = windows_error(text)
            self.assertEqual(rui3_serial.error_kind(exc), rui3_serial.IN_USE, text)
            self.assertEqual(rui3_serial.open_error("COM5", exc), IN_USE % text)

    def test_windows_not_found(self):
        exc = windows_error("could not open port 'COM5': FileNotFoundError(2, 'The system cannot "
                            "find the file specified.', None, 2)")
        self.assertEqual(rui3_serial.error_kind(exc), rui3_serial.NOT_FOUND)
        self.assertEqual(rui3_serial.open_error("COM5", exc),
                         "COM5 was not found; is the board connected? Ports present: COM1, "
                         "COM3 (1915:521F), COM4 (1A86:7523).")

    def test_windows_error_attribute(self):
        class WindowsOSError(OSError):
            winerror = 5
        self.assertEqual(rui3_serial.error_kind(WindowsOSError(13, "Access is denied")),
                         rui3_serial.IN_USE)

    def test_posix_busy(self):
        exc = posix_error(errno.EBUSY)
        self.assertEqual(rui3_serial.open_error("COM5", exc), IN_USE % (
            "could not open port /dev/ttyACM0: [Errno %d] %s: '/dev/ttyACM0'"
            % (errno.EBUSY, os.strerror(errno.EBUSY))))
        # pyserial's own exclusive lock (exclusive=True), held by another program.
        locked = serial.SerialException(errno.EAGAIN, "Could not exclusively lock port "
                                                      "/dev/ttyACM0: [Errno 11] Resource "
                                                      "temporarily unavailable")
        self.assertEqual(rui3_serial.error_kind(locked), rui3_serial.IN_USE)

    def test_posix_not_found(self):
        for code in (errno.ENOENT, errno.ENXIO, errno.ENODEV):
            self.assertEqual(rui3_serial.error_kind(posix_error(code)), rui3_serial.NOT_FOUND)
        self.assertEqual(rui3_serial.open_error("/dev/ttyACM0", posix_error(errno.ENOENT)),
                         "/dev/ttyACM0 was not found; is the board connected? Ports present: "
                         "COM1, COM3 (1915:521F), COM4 (1A86:7523).")

    def test_posix_permission(self):
        message = rui3_serial.open_error("/dev/ttyACM0", posix_error(errno.EACCES))
        self.assertTrue(message.startswith("/dev/ttyACM0 could not be opened: permission denied. "
                                           "On Linux the user needs to be in the group that owns "
                                           "the port (usually dialout"), message)
        self.assertIn("[Errno 13]", message)

    def test_other_errors(self):
        exc = posix_error(errno.EIO)
        self.assertEqual(rui3_serial.error_kind(exc), rui3_serial.OTHER)
        self.assertEqual(rui3_serial.open_error("/dev/ttyACM0", exc),
                         "/dev/ttyACM0 could not be opened: could not open port /dev/ttyACM0: "
                         "[Errno %d] %s: '/dev/ttyACM0'" % (errno.EIO, os.strerror(errno.EIO)))

    def test_no_ports(self):
        with mock.patch("serial.tools.list_ports.comports", lambda: []):
            self.assertEqual(rui3_serial.open_error("COM5", posix_error(errno.ENOENT, "COM5")),
                             "COM5 was not found; is the board connected? No serial ports are "
                             "present.")

        def broken():
            raise OSError("no port list")
        with mock.patch("serial.tools.list_ports.comports", broken):
            self.assertEqual(rui3_serial.open_error("COM5", posix_error(errno.ENOENT, "COM5")),
                             "COM5 was not found; is the board connected?")

    def test_snapshot(self):
        self.assertEqual(rui3_serial.snapshot(), {
            "COM1": (None, None, None), "COM3": (0x1915, 0x521F, None),
            "COM4": (0x1A86, 0x7523, None)})
        self.assertEqual(rui3_serial.describe_ports(rui3_serial.snapshot()),
                         "COM1, COM3 (1915:521F), COM4 (1A86:7523)")


@unittest.skipUnless(HAVE_SERIAL, "needs pyserial")
class OpenPortTest(unittest.TestCase):
    def setUp(self):
        for name, value in (("ACCESS_GRACE", 0.3), ("RETRY_INTERVAL", 0.02)):
            patcher = mock.patch.object(rui3_serial, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch("serial.tools.list_ports.comports", fakeserial.comports)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.link = fakeserial.MemoryLink("COM5", vid=0x1915, pid=0x521F)
        self.addCleanup(self.link.close)

    def later(self, seconds, action):
        timer = threading.Timer(seconds, action)
        timer.start()
        self.addCleanup(timer.cancel)

    def test_opens_with_settings(self):
        with rui3_serial.open_port(self.link.port, baudrate=9600, timeout=0.1) as port:
            port.write(b"at\r\n")
            self.assertEqual(self.link.read(16, 1), (b"at\r\n", 9600))
            self.assertEqual(port.timeout, 0.1)

    def test_access_denied_shorter_than_the_grace(self):
        monitor = serial.serial_for_url(self.link.port)
        self.later(0.15, monitor.close)
        start = time.time()
        with mock.patch.object(rui3_serial, "ACCESS_GRACE", 1.0):
            rui3_serial.open_port(self.link.port).close()
        self.assertGreaterEqual(time.time() - start, 0.15)

    def test_refused_twice_then_open(self):
        refused = windows_error("could not open port 'fake://COM5': PermissionError(13, 'Access "
                                "is denied.', None, 5)")
        self.link.open_errors.extend([refused, refused])
        rui3_serial.open_port(self.link.port).close()
        self.assertEqual(self.link.open_errors, [])

    def test_access_denied_longer_than_the_grace(self):
        # A port another program holds is reported after the grace, not at
        # the deadline.
        monitor = serial.serial_for_url(self.link.port)
        self.addCleanup(monitor.close)
        start = time.time()
        with self.assertRaises(rui3_serial.PortError) as caught:
            rui3_serial.open_port(self.link.port, time.time() + 30)
        elapsed = time.time() - start
        self.assertGreaterEqual(elapsed, rui3_serial.ACCESS_GRACE)
        self.assertLess(elapsed, rui3_serial.ACCESS_GRACE + 1)
        self.assertIn("fake://COM5 could not be opened: another program, such as a serial "
                      "monitor, may be holding it.", str(caught.exception))

    def test_grace_is_short(self):
        # The tests above shorten it; a held port is reported within about 2 s.
        self.assertLessEqual(ACCESS_GRACE, 2.0)

    def test_not_found_until_the_deadline(self):
        other = fakeserial.MemoryLink("COM4", vid=0x1A86, pid=0x7523)
        self.addCleanup(other.close)
        start = time.time()
        with self.assertRaises(rui3_serial.PortError) as caught:
            rui3_serial.open_port("fake://COM9", start + 0.3)
        self.assertGreaterEqual(time.time() - start, 0.3)
        self.assertEqual(str(caught.exception),
                         "fake://COM9 was not found; is the board connected? Ports present: "
                         "fake://COM4 (1A86:7523), fake://COM5 (1915:521F).")

    def test_not_found_then_back(self):
        self.link.unplug()
        self.later(0.15, self.link.plug)
        rui3_serial.open_port(self.link.port, time.time() + 5).close()

    def test_not_found_without_deadline(self):
        self.link.unplug()
        start = time.time()
        with self.assertRaisesRegex(rui3_serial.PortError, "was not found"):
            rui3_serial.open_port(self.link.port)
        self.assertLess(time.time() - start, rui3_serial.RETRY_INTERVAL)

    def test_unknown_url(self):
        with self.assertRaisesRegex(rui3_serial.PortError,
                                    r"^nope://x could not be opened: invalid URL"):
            rui3_serial.open_port("nope://x")


class UsbIdsTest(unittest.TestCase):
    def test_forms(self):
        self.assertEqual(rui3_serial.usb_ids([["0x1915", "0x521F"], "1A86:7523", (0x239A, 0x8029)]),
                         {(0x1915, 0x521F), (0x1A86, 0x7523), (0x239A, 0x8029)})
        self.assertEqual(rui3_serial.usb_ids(None), set())


class SeveralPortsTest(unittest.TestCase):
    # The ports of the Windows session: a RAK4631 and two CH340 boards.
    PORTS = {"COM1": (None, None, None), "COM3": (0x1915, 0x521F, "D6E00B4DCE96"),
             "COM4": (0x1A86, 0x7523, None), "COM5": (0x1A86, 0x7523, None)}
    CH340 = [["0x1A86", "0x7523"]]

    def test_two_boards_with_the_same_ids(self):
        message = rui3_serial.several_ports(self.PORTS, self.CH340, "rak11720", "rak11720")
        self.assertEqual(
            message,
            "2 serial ports have the USB ids of the rak11720 board: COM4 (1A86:7523), "
            "COM5 (1A86:7523). Other boards can have the same ids, so which of them to flash is "
            "not known. Set upload_port to the right one, for example upload_port = COM4 under "
            "[env:rak11720] in platformio.ini, --upload-port COM4 with pio run -t upload, or the "
            "port button in "
            "the PlatformIO IDE's status bar. Or connect only that board.")

    def test_one_board(self):
        # Another board with other ids and a port without USB ids do not count.
        self.assertIsNone(rui3_serial.several_ports(self.PORTS, [["0x1915", "0x521F"]], "rak4631", "rak4631"))
        alone = dict((k, v) for k, v in self.PORTS.items() if k != "COM5")
        self.assertIsNone(rui3_serial.several_ports(alone, self.CH340, "rak3172", "rak3172"))

    def test_no_board(self):
        self.assertIsNone(rui3_serial.several_ports({}, self.CH340, "rak3172", "rak3172"))
        self.assertIsNone(rui3_serial.several_ports(self.PORTS, [], "rak3172", "rak3172"))

    def test_serial_numbers_tell_boards_apart(self):
        ports = {"/dev/ttyACM1": (0x1915, 0x521F, "F00D"), "/dev/ttyACM0": (0x1915, 0x521F, "D6E00B4DCE96")}
        message = rui3_serial.several_ports(ports, [["0x1915", "0x521F"]], "rak4631", "wisblock")
        self.assertIn("/dev/ttyACM0 (1915:521F, serial number D6E00B4DCE96), "
                      "/dev/ttyACM1 (1915:521F, serial number F00D).", message)
        self.assertIn("upload_port = /dev/ttyACM0 under [env:wisblock]", message)


if __name__ == "__main__":
    unittest.main()

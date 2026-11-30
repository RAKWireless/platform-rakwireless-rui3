"""
Tests for builder/stm32_ymodem.py.

The serial upload runs against a simulated RUI3 STM32WLE board: the firmware
(an AT console at a given baud rate, or a sketch that uses the port for its
own data) and the RUI3 bootloader, whose YMODEM receiver follows ST's IAP
implementation (a 'C' whenever it has waited for a block, ACK then 'C' for
the header, ACK for EOT). Bytes sent at a baud rate the listening side does
not use are dropped, so the baud rate search is tested too. Like the real
bootloader, which reads the UART only between replies, the simulated one
loses what arrives while it is still sending an answer.

Each upload test runs twice: on an in-memory port (every OS) and on a
pseudo-terminal (POSIX only), and on a host with both the board must hear the
same commands at the same rates on each.

    python -m unittest discover -s tests
"""

import binascii
import errno
import os
import shutil
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(TESTS_DIR), "builder"))
sys.path.insert(0, TESTS_DIR)
import fakeserial  # noqa: E402
import stm32_ymodem as ym  # noqa: E402

try:
    import serial  # noqa: F401
    HAVE_SERIAL = True
except ImportError:
    HAVE_SERIAL = False

HAVE_PTY = HAVE_SERIAL and fakeserial.HAVE_PTY

SOH, STX, EOT, ACK, NAK, CAN = 0x01, 0x02, 0x04, 0x06, 0x15, 0x18
# Time the simulated bootloader takes per character of an answer (a real one
# at 115200 baud: 87 us), long enough to make the window visible on a pty.
ANSWER_CHAR_TIME = 0.001


class FakeStm32Board(threading.Thread):
    def __init__(self, link, app_baud=115200, at_console=True, in_bootloader=False,
                 nak_block=None, nak_first_eot=False, refuse=False, silent=False,
                 version="4.3.0"):
        super().__init__(daemon=True)
        self.link = link
        self.app_baud = app_baud
        self.version = version
        self.at_console = at_console
        self.state = "bootloader" if in_bootloader else "firmware"
        self.nak_block, self.nak_first_eot, self.refuse = nak_block, nak_first_eot, refuse
        self.silent = silent
        self.stop = False
        self.error = None
        self.log = []
        self.recorder = fakeserial.Recorder()
        self.name = self.size = self.image = None

    @property
    def heard(self):
        return self.recorder.heard

    # -- I/O ------------------------------------------------------------
    def read_byte(self, timeout):
        """(byte, baud rate it was sent at) or None."""
        data, baud = self.link.read(1, timeout)
        if not data:
            return None
        return bytearray(data)[0], baud

    def read_exact(self, size, timeout=1.0):
        out = bytearray()
        while len(out) < size:
            got = self.read_byte(timeout)
            if got is None:
                return None
            out.append(got[0])
        return bytes(out)

    def send(self, data):
        self.link.write(bytes(data))

    def answer(self, text):
        """A bootloader answer: sent at serial speed, input arriving meanwhile is lost."""
        for char in bytearray(text):
            self.link.write(bytes((char,)))
            time.sleep(ANSWER_CHAR_TIME)
        while True:
            data, baud = self.link.read(256, 0)
            if not data:
                break
            self.recorder.feed(data, baud)
            self.log.append("lost %r" % data)

    # -- Firmware and bootloader command lines ---------------------------
    def run(self):
        try:
            line = bytearray()
            while not self.stop:
                if self.state == "ymodem":
                    self.receive()
                    continue
                got = self.read_byte(0.05)
                if got is None or self.silent:
                    continue
                byte, baud = got
                self.recorder.feed(bytes((byte,)), baud)
                rate = self.app_baud if self.state == "firmware" else 115200
                if baud != rate:
                    continue  # garbage at this baud rate
                if byte in (0x0D, 0x0A):
                    if line:
                        self.command(bytes(line).lower())
                    line = bytearray()
                else:
                    line.append(byte)
        except Exception as exc:  # reported by the test
            self.error = exc

    def command(self, line):
        if self.state == "firmware":
            if line == b"at+boot":
                self.log.append("at+boot at %d" % self.app_baud)
                self.state = "bootloader"
                self.send(b"<BOOT MODE>\r\n")
            elif self.at_console:
                if line == b"at+ver=?":
                    self.send(b"AT+VER=RUI_%s_RAK3172-E\r\nOK\r\n" % self.version.encode())
                else:
                    self.send(b"OK\r\n" if line == b"at" else b"AT_COMMAND_NOT_FOUND\r\n")
        elif line == b"at+update":
            self.log.append("at+update")
            self.state = "ymodem"
        else:
            self.answer(b"AT not support.\r\n")

    # -- YMODEM receiver ---------------------------------------------------
    def receive(self):
        expected, data, file_done, nakked_eot = 0, bytearray(), False, False
        while not self.stop:
            got = self.read_byte(0.3)
            if got is None:
                self.send(b"C")  # ask for a block
                continue
            start, baud = got
            if start == EOT:
                self.recorder.event("EOT", baud)
                if self.nak_first_eot and not nakked_eot:
                    nakked_eot = True
                    self.send(bytes((NAK,)))
                    continue
                self.send(bytes((ACK,)))
                file_done, expected = True, 0
                continue
            if start not in (SOH, STX):
                continue
            size = 1024 if start == STX else 128
            rest = self.read_exact(size + 4)
            if rest is None:
                self.send(b"C")
                continue
            seq, inv, payload, check = rest[0], rest[1], rest[2:2 + size], rest[2 + size:]
            if seq != 0xFF - inv or struct.unpack(">H", check)[0] != binascii.crc_hqx(payload, 0):
                self.send(bytes((NAK,)))
                continue
            self.recorder.event("block %d" % seq, baud)
            if seq != expected & 0xFF:
                self.send(bytes((NAK,)))
                continue
            if expected == 0:
                if file_done:
                    assert payload == bytes(size), "batch must end with an empty header"
                    self.send(bytes((ACK,)))
                    self.image = bytes(data[:self.size])
                    self.log.append("done")
                    self.state = "done"
                    return
                name, length = payload.split(b"\0")[:2]
                if self.refuse:
                    self.send(bytes((CAN, CAN)))
                    self.state = "done"
                    return
                self.name, self.size = name.decode(), int(length)
                self.send(bytes((ACK,)) + b"C")
            else:
                if seq == self.nak_block:
                    self.nak_block = None
                    self.send(bytes((NAK,)))
                    continue
                data += payload
                self.send(bytes((ACK,)))
            expected += 1


class Stm32Uploads(fakeserial.LinkVariants):
    """The upload tests; a subclass picks the link they run on."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.image = os.urandom(5000)  # 5 blocks, the last one padded
        self.path = os.path.join(self.tmp, "firmware.bin")
        with open(self.path, "wb") as f:
            f.write(self.image)
        self.saved = {name: getattr(ym, name) for name in
                      ("TYPE_GAP", "LINE_GAP", "REPLY_WAIT", "RESTART_WAIT", "START_TIMEOUT",
                       "QUIET", "UPDATE_WAIT")}
        ym.QUIET, ym.UPDATE_WAIT = 0.1, 1.0
        # Typed characters come slower than an answer takes, as on hardware.
        ym.TYPE_GAP, ym.LINE_GAP, ym.REPLY_WAIT, ym.RESTART_WAIT = 0.03, 0.05, 0.4, 0.05
        ym.START_TIMEOUT = 5.0
        # Nothing looks at the host's real ports.
        patcher = mock.patch("serial.tools.list_ports.comports", fakeserial.comports)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(ym, name, value)
        shutil.rmtree(self.tmp)

    def run_upload(self, link, expected_version, board_options):
        board = FakeStm32Board(link, **board_options)
        board.start()
        lines = []
        try:
            ym.upload(self.path, link.port, log=lines.append,
                      expected_version=expected_version)
            error = None
        except ym.UploadError as exc:
            error = exc
        finally:
            board.stop = True
            board.join(3)
            link.close()
        self.assertIsNone(board.error)
        return error, board, lines

    def upload(self, expected_version=None, **board_options):
        error, board, lines = self.run_upload(self.make_link(), expected_version, board_options)
        self.record(board.heard, lambda: self.run_upload(
            self.make_link(memory=True), expected_version, board_options)[1].heard)
        return error, board, lines

    def assert_programmed(self, error, board):
        self.assertIsNone(error)
        self.assertEqual(board.name, "firmware.bin")
        self.assertEqual(board.size, len(self.image))
        self.assertEqual(board.image, self.image)

    def test_upload_from_at_console(self):
        error, board, lines = self.upload(expected_version="4.3.0")
        self.assert_programmed(error, board)
        # Characters typed while the bootloader answers are lost, as on hardware.
        events = [e for e in board.log if not e.startswith("lost")]
        self.assertEqual(events, ["at+boot at 115200", "at+update", "done"])
        self.assertIn("Device programmed.", lines)
        commands = [line for line, _ in board.heard if not line.startswith("block")]
        self.assertEqual(commands, ["at+", "at+", "AT+VER=?", "at", "at+boot", "at+", "at+",
                                    "at+update", "EOT"])
        self.assertEqual(set(baud for _, baud in board.heard), {115200})

    def test_upload_while_sketch_uses_the_port(self):
        # RUI3 catches at+boot even when the sketch owns the serial port, so
        # no answer to "at" is needed (RAK's uploader insists on one). There
        # is no AT console to ask for the version either.
        error, board, _ = self.upload(expected_version="4.3.0", at_console=False)
        self.assert_programmed(error, board)

    def test_upload_refuses_another_major_version(self):
        error, board, _ = self.upload(expected_version="4.3.0", version="5.0.2")
        self.assertIn("the board runs RUI_5.0.2_RAK3172-E", str(error))
        self.assertIn("upload_flags = --force", str(error))
        self.assertNotIn("at+boot at 115200", board.log)
        # Same major version, and the 5.x spelling of platform.txt's version.
        error, board, _ = self.upload(expected_version="RUI_5.0.2", version="5.1.0")
        self.assert_programmed(error, board)

    def test_upload_finds_the_console_baud_rate(self):
        error, board, lines = self.upload(app_baud=9600)
        self.assert_programmed(error, board)
        self.assertIn("at+boot at 9600", board.log)
        self.assertIn("AT console found at 9600 baud", lines)
        # Probed at 115200 first, where the firmware hears nothing, then found
        # at 9600; the bootloader is back at 115200.
        self.assertEqual([(line, baud) for line, baud in board.heard if line == "at"],
                         [("at", 115200), ("at", 115200), ("at", 9600), ("at", 9600)])
        self.assertEqual([baud for line, baud in board.heard if line == "at+boot"],
                         [115200, 9600])
        self.assertEqual([baud for line, baud in board.heard if line == "at+update"], [115200])

    def test_upload_from_bootloader(self):
        error, board, lines = self.upload(in_bootloader=True)
        self.assert_programmed(error, board)
        self.assertIn("The board is in its bootloader", lines)
        self.assertNotIn("at+boot at 115200", board.log)

    def test_upload_resends_refused_blocks(self):
        error, board, _ = self.upload(nak_block=3, nak_first_eot=True)
        self.assert_programmed(error, board)
        blocks = [line for line, _ in board.heard if line.startswith("block") or line == "EOT"]
        self.assertEqual(blocks, ["block 0", "block 1", "block 2", "block 3", "block 3",
                                  "block 4", "block 5", "EOT", "EOT", "block 0"])

    def test_upload_refused(self):
        error, _, _ = self.upload(refuse=True)
        self.assertIn("cancelled", str(error))

    def test_no_board(self):
        ym.REPLY_WAIT = 0.1
        error, _, _ = self.upload(silent=True)
        self.assertIn("neither RUI3 firmware nor the RUI3 bootloader", str(error))


@unittest.skipUnless(HAVE_SERIAL, "needs pyserial")
class Stm32UploadMemoryTest(Stm32Uploads, unittest.TestCase):
    memory = True

    # Only the in-memory port refuses a second open, as Windows does, and is
    # listed among the ports present.
    def test_port_held_by_another_program(self):
        saved, ym.rui3_serial.ACCESS_GRACE = ym.rui3_serial.ACCESS_GRACE, 0.3
        link = self.make_link()
        monitor = serial.serial_for_url(link.port)
        try:
            error, board, _ = self.run_upload(link, None, {})
        finally:
            ym.rui3_serial.ACCESS_GRACE = saved
            monitor.close()
        self.assertIn("another program, such as a serial monitor, may be holding it", str(error))
        self.assertEqual(board.heard, [])

    def test_port_not_found(self):
        other = fakeserial.MemoryLink("COM4", vid=0x1A86, pid=0x7523)
        try:
            with self.assertRaisesRegex(ym.UploadError,
                                        r"fake://COM9 was not found; is the board connected\? "
                                        r"Ports present: fake://COM4 \(1A86:7523\)"):
                ym.upload(self.path, "fake://COM9", log=lambda _: None)
        finally:
            other.close()


@unittest.skipUnless(HAVE_PTY, "needs pyserial and a POSIX pty")
class Stm32UploadPtyTest(Stm32Uploads, unittest.TestCase):
    memory = False


class Stm32BlockTest(unittest.TestCase):
    def test_block_format(self):
        self.assertEqual(ym.crc16(b"123456789"), 0x31C3)  # CRC-16/XMODEM check value
        block = ym.make_block(1, b"\x1a" * 1024)
        self.assertEqual(block[:3], b"\x02\x01\xfe")
        self.assertEqual(len(block), 3 + 1024 + 2)
        self.assertEqual(ym.make_block(0, b"x" * 128, use_crc=False)[-1], (ord("x") * 128) & 0xFF)
        header = ym.header_payload("firmware.bin", 5000)
        self.assertEqual(header[:18], b"firmware.bin\x005000\x00")
        self.assertEqual(len(header), 1024)


class RejectingPort(object):
    """A port whose driver takes only 115200 baud, and reports any other rate
    with `error`, the way pyserial passes it on."""

    def __init__(self, error):
        self.error = error
        self.rate = None

    @property
    def baudrate(self):
        return self.rate

    @baudrate.setter
    def baudrate(self, value):
        if value != 115200:
            raise self.error
        self.rate = value


@unittest.skipUnless(HAVE_SERIAL, "needs pyserial")
class Stm32BaudrateTest(unittest.TestCase):
    """The AT console search skips a rate the driver rejects. On macOS pyserial
    sets rates above 230400 with an ioctl that a driver may refuse with ENOTTY
    (a pseudo-terminal does) or EINVAL."""

    def test_rate_the_driver_rejects_is_skipped(self):
        for code in (errno.ENOTTY, errno.EINVAL):
            port = RejectingPort(OSError(code, os.strerror(code)))
            self.assertFalse(ym._set_baudrate(port, 921600))
            self.assertTrue(ym._set_baudrate(port, 115200))
            self.assertEqual(port.baudrate, 115200)

    def test_pyserial_errors_are_skipped(self):
        for error in (serial.SerialException("unsupported"), ValueError("Invalid baud rate")):
            self.assertFalse(ym._set_baudrate(RejectingPort(error), 921600))

    def test_other_os_errors_stop_the_search(self):
        port = RejectingPort(OSError(errno.EIO, os.strerror(errno.EIO)))
        with self.assertRaises(OSError):
            ym._set_baudrate(port, 921600)


if __name__ == "__main__":
    unittest.main()

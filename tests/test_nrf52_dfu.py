"""
Tests for builder/nrf52_dfu.py.

The package layout was checked byte for byte against packages from nrfutil
6.1.7 (`nrfutil pkg generate`, as the RUI3 Arduino recipe runs it): the
manifest, the image and the init packet are identical except the signature,
whose nonce nrfutil picks at random. These tests pin that layout down without
needing nrfutil or a BSP, and run the serial upload against a simulated
bootloader that checks the init packet signature and the image hash the way
the nRF5 SDK bootloader does. Each upload test runs on an in-memory port
(every OS), where the board leaves the port list on at+boot and comes back,
and on a pseudo-terminal (POSIX only); on a host with both, the bootloader
must hear the same on each. The bootloader's port is followed through
scripted port lists too.

    python -m unittest discover -s tests
"""

import base64
import binascii
import hashlib
import json
import os
import shutil
import struct
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(TESTS_DIR), "builder"))
sys.path.insert(0, TESTS_DIR)
import fakeserial  # noqa: E402
import nrf52_dfu as dfu  # noqa: E402

try:
    import serial  # noqa: F401
    HAVE_PYSERIAL = True
except ImportError:
    HAVE_PYSERIAL = False

HAVE_PTY = HAVE_PYSERIAL and fakeserial.HAVE_PTY
RAK4631 = {"vid": 0x1915, "pid": 0x521F}

# RFC 6979, A.2.5 (P-256): private key and the signature of "sample" with SHA-256.
RFC6979_KEY = int("C9AFA9D845BA75166B5C215767B1D6934E50C3DB36E89B127B8A622B120F6721", 16)
RFC6979_R = int("EFD48B2AACB6A8FD1140DD9CD45E81D69D2C877B56AAF991C34D0EA84EAF3716", 16)
RFC6979_S = int("F7CB1C942D657C41D436C7A1B6E29F65F3E900DBB9AFF4064DC4AB2F843ACDA8", 16)


def sec1_pem(secret):
    """PEM "EC PRIVATE KEY" (SEC 1) for a P-256 scalar, as nrfutil writes them."""
    x, y = dfu._scalar_mult(secret, dfu._G)
    public = b"\x04" + dfu._bytes32(x) + dfu._bytes32(y)
    body = (b"\x02\x01\x01" + b"\x04\x20" + dfu._bytes32(secret)
            + b"\xa0\x0a\x06\x08" + dfu._PRIME256V1_OID
            + b"\xa1\x44\x03\x42\x00" + public)
    der = b"\x30" + bytes(bytearray((len(body),))) + body
    b64 = base64.b64encode(der).decode("ascii")
    lines = [b64[i:i + 64] for i in range(0, len(b64), 64)]
    return "-----BEGIN EC PRIVATE KEY-----\n%s\n-----END EC PRIVATE KEY-----\n" % "\n".join(lines)


def hex_records(segments):
    """Intel HEX text for {address: data}, with extended linear address records."""
    out, upper = [], None

    def record(rtype, address, data):
        raw = bytearray((len(data), (address >> 8) & 0xFF, address & 0xFF, rtype)) + data
        raw.append((-sum(raw)) & 0xFF)
        out.append(":" + binascii.hexlify(bytes(raw)).decode().upper())

    for base, data in sorted(segments.items()):
        for offset in range(0, len(data), 16):
            address = base + offset
            if address >> 16 != upper:
                upper = address >> 16
                record(0x04, 0, struct.pack(">H", upper))
            record(0x00, address & 0xFFFF, bytearray(data[offset:offset + 16]))
    record(0x01, 0, bytearray())
    return "\n".join(out) + "\n"


def pb_fields(data):
    """Minimal protobuf reader: {field: [values]}."""
    data, out, i = bytearray(data), {}, 0

    def varint(i):
        shift = value = 0
        while True:
            b = data[i]
            i += 1
            value |= (b & 0x7F) << shift
            shift += 7
            if not b & 0x80:
                return value, i

    while i < len(data):
        key, i = varint(i)
        if key & 7 == 0:
            value, i = varint(i)
        elif key & 7 == 2:
            n, i = varint(i)
            value, i = bytes(data[i:i + n]), i + n
        else:
            raise ValueError("unexpected wire type")
        out.setdefault(key >> 3, []).append(value)
    return out


def decode_init_packet(dat):
    signed = pb_fields(pb_fields(dat)[2][0])
    command = pb_fields(signed[1][0])
    init_bytes = command[2][0]
    init = pb_fields(init_bytes)
    signature = signed[3][0]
    return {
        "op_code": command[1][0],
        "init_bytes": init_bytes,
        "fw_version": init[1][0],
        "hw_version": init[2][0],
        "sd_req": [pb_fields(b"\x08" + init[3][0])[1][0]],  # single packed varint
        "type": init[4][0],
        "app_size": init[7][0],
        "hash_type": pb_fields(init[8][0])[1][0],
        "hash": pb_fields(init[8][0])[2][0][::-1],
        "boot_validation": pb_fields(init[10][0])[1][0],
        "signature_type": signed[2][0],
        "r": dfu._int32(signature[:32][::-1]),
        "s": dfu._int32(signature[32:][::-1]),
    }


OPCODES = {dfu.OP_CREATE: "create", dfu.OP_SET_PRN: "set PRN", dfu.OP_CRC: "CRC",
           dfu.OP_EXECUTE: "execute", dfu.OP_SELECT: "select", dfu.OP_MTU: "MTU",
           dfu.OP_WRITE: "write", dfu.OP_PING: "ping"}


class FakeBootloader(threading.Thread):
    """Device side of the RUI3 serial update.

    On at+boot the board leaves the bus for `away` seconds and comes back as
    the bootloader, under the name `renames[0]` if given; after each image
    but the last one it restarts the same way, under the next name.
    """

    def __init__(self, link, public, mtu=131, reject_with=None, images=1, away=0.2,
                 renames=()):
        super(FakeBootloader, self).__init__()
        self.daemon = True
        self.link, self.public, self.mtu, self.reject_with = link, public, mtu, reject_with
        self.images, self.away, self.renames = images, away, list(renames)
        self.events, self.error, self.done, self.stop = [], None, False, False
        self.recorder = fakeserial.Recorder()
        self.command, self.data, self.current = bytearray(), bytearray(), None
        self.object_start = self.object_size = 0
        self.init = None

    @property
    def heard(self):
        return self.recorder.heard

    def read_byte(self):
        """(byte, baud) once one arrives; None once the test stops the board."""
        while not self.stop:
            data, baud = self.link.read(1, 0.05)
            if data:
                return bytearray(data)[0], baud
        return None

    def send(self, payload):
        self.link.write(dfu.slip_encode(payload))

    def reply(self, opcode, payload=b""):
        self.send(bytearray((dfu.OP_RESPONSE, opcode, dfu.RES_SUCCESS)) + payload)

    def restart(self):
        """Leave the bus and come back, as the board does into the bootloader."""
        self.link.unplug()
        time.sleep(self.away)
        self.link.plug(self.renames.pop(0) if self.renames else None)

    def run(self):
        try:
            seen = b""
            while not seen.endswith(b"at+boot\r\n"):
                got = self.read_byte()
                if got is None:
                    return
                seen += bytes(bytearray((got[0],)))
                self.recorder.feed(bytes(bytearray((got[0],))), got[1])
            self.events.append("at+boot")
            self.restart()
            frame, escaped = bytearray(), False
            while not self.done:
                got = self.read_byte()
                if got is None:
                    return
                byte, baud = got
                if escaped:
                    frame.append({dfu.SLIP_ESC_END: dfu.SLIP_END, dfu.SLIP_ESC_ESC: dfu.SLIP_ESC}[byte])
                    escaped = False
                elif byte == dfu.SLIP_ESC:
                    escaped = True
                elif byte == dfu.SLIP_END:
                    if frame:
                        self.recorder.event(OPCODES.get(frame[0], "0x%02X" % frame[0]), baud)
                        self.handle(bytes(frame))
                    frame = bytearray()
                else:
                    frame.append(byte)
        except Exception as exc:  # reported by the test
            self.error = exc

    def handle(self, frame):
        frame = bytearray(frame)
        op = frame[0]
        if op == dfu.OP_PING:
            self.reply(op, frame[1:2])
        elif op == dfu.OP_SET_PRN:
            self.reply(op)
        elif op == dfu.OP_MTU:
            self.reply(op, struct.pack("<H", self.mtu))
        elif op == dfu.OP_SELECT:
            buf, limit = (self.command, 512) if frame[1] == dfu.OBJ_COMMAND else (self.data, 4096)
            self.reply(op, struct.pack("<III", limit, len(buf), binascii.crc32(bytes(buf)) & 0xFFFFFFFF))
        elif op == dfu.OP_CREATE:
            kind, size = struct.unpack("<BI", bytes(frame[1:6]))
            self.current = kind
            if kind == dfu.OBJ_COMMAND:
                self.command = bytearray()
            else:
                assert self.init is not None, "data object before a valid init packet"
                assert size <= 4096, "data object larger than the bootloader's buffer"
                self.object_start, self.object_size = len(self.data), size
            self.reply(op)
        elif op == dfu.OP_WRITE:
            assert len(dfu.slip_encode(bytes(frame))) <= self.mtu, "frame exceeds the MTU"
            (self.command if self.current == dfu.OBJ_COMMAND else self.data).extend(frame[1:])
        elif op == dfu.OP_CRC:
            buf = self.command if self.current == dfu.OBJ_COMMAND else self.data
            self.reply(op, struct.pack("<II", len(buf), binascii.crc32(bytes(buf)) & 0xFFFFFFFF))
        elif op == dfu.OP_EXECUTE:
            if self.reject_with is not None:
                self.send(bytearray((dfu.OP_RESPONSE, op, dfu.RES_EXTENDED_ERROR, self.reject_with)))
                return
            if self.current == dfu.OBJ_COMMAND:
                init = decode_init_packet(bytes(self.command))
                assert dfu.ecdsa_verify(self.public, init["init_bytes"], init["r"], init["s"]), \
                    "init packet signature does not verify"
                self.init = init
                self.events.append("init packet")
            else:
                assert len(self.data) - self.object_start == self.object_size, "object incomplete"
            self.reply(op)
            if self.current == dfu.OBJ_DATA and len(self.data) == self.init["app_size"]:
                assert hashlib.sha256(bytes(self.data)).digest() == self.init["hash"], "image hash mismatch"
                self.events.append("image %d bytes" % len(self.data))
                self.images -= 1
                if not self.images:
                    self.done = True
                    return
                # Activates the image and restarts, once the uploader has had
                # time to read the answer.
                self.command, self.data, self.init = bytearray(), bytearray(), None
                time.sleep(0.3)
                self.restart()


class Nrf52DfuTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.key_path = os.path.join(self.tmp, "private.key")
        with open(self.key_path, "w") as f:
            f.write(sec1_pem(RFC6979_KEY))
        self.public = dfu._scalar_mult(RFC6979_KEY, dfu._G)
        # An application at 0x26000 with a gap, plus data the image must not
        # contain: the MBR page and a UICR register.
        self.hex_path = os.path.join(self.tmp, "firmware.hex")
        app = bytes(bytearray(range(256))) * 9 + b"\x01\x02\x03"
        with open(self.hex_path, "w") as f:
            f.write(hex_records({0x0: b"\xaa" * 32, 0x26000: app, 0x27000: b"\x55" * 6,
                                 0x10001014: b"\x00\xf0\x0f\x00"}))
        self.app = app

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def package(self, name="firmware.zip"):
        path = os.path.join(self.tmp, name)
        dfu.make_package(self.hex_path, path, self.key_path, [0x0100], 52, 1)
        return path

    def test_rfc6979_vector(self):
        self.assertEqual(dfu.ecdsa_sign(RFC6979_KEY, b"sample"), (RFC6979_R, RFC6979_S))
        self.assertEqual(dfu.load_signing_key(self.key_path), RFC6979_KEY)

    def test_application_image(self):
        image = dfu.application_image(self.hex_path)
        gap = 0x27000 - 0x26000 - len(self.app)
        self.assertEqual(image[:len(self.app)], self.app)
        self.assertEqual(image[len(self.app):len(self.app) + gap], b"\xff" * gap)
        self.assertEqual(image[0x1000:0x1006], b"\x55" * 6)
        self.assertEqual(len(image), 0x1008)  # 0x1006 rounded up to a word

    def test_package(self):
        path = self.package()
        with zipfile.ZipFile(path) as z:
            self.assertEqual(z.namelist(), ["manifest.json", "firmware.dat", "firmware.bin"])
            self.assertEqual(json.loads(z.read("manifest.json").decode()), {
                "manifest": {"application": {"bin_file": "firmware.bin", "dat_file": "firmware.dat"}}})
            image, dat = z.read("firmware.bin"), z.read("firmware.dat")
        self.assertEqual(image, dfu.application_image(self.hex_path))
        init = decode_init_packet(dat)
        self.assertEqual((init["op_code"], init["fw_version"], init["hw_version"], init["sd_req"],
                          init["type"], init["app_size"], init["hash_type"], init["boot_validation"],
                          init["signature_type"]),
                         (1, 1, 52, [0x0100], 0, len(image), 3, 1, 0))
        self.assertEqual(init["hash"], hashlib.sha256(image).digest())
        self.assertTrue(dfu.ecdsa_verify(self.public, init["init_bytes"], init["r"], init["s"]))
        # Byte layout of the init packet nrfutil 6.1.7 writes for an
        # application (taken from one of its packages), signature aside.
        def varint(n):
            return bytes(bytearray((n & 0x7F | 0x80, n >> 7))) if n > 0x7F else bytes(bytearray((n,)))
        expected_init = (binascii.unhexlify("08011034" "1a028002" "20002800300038") + varint(len(image))
                         + binascii.unhexlify("42240803" "1220") + hashlib.sha256(image).digest()[::-1]
                         + binascii.unhexlify("4800" "520408011200"))
        command = binascii.unhexlify("0801") + b"\x12" + varint(len(expected_init)) + expected_init
        signed = b"\x0a" + varint(len(command)) + command + binascii.unhexlify("10001a40")
        self.assertEqual(dat[:-64], b"\x12" + varint(len(signed) + 64) + signed)
        with open(path, "rb") as a, open(self.package("again.zip"), "rb") as b:
            self.assertEqual(a.read(), b.read(), "packages are not reproducible")
        # zipfile marks entries made on Windows as MS-DOS ones: the package must
        # not depend on it.
        with mock.patch.object(sys, "platform", "win32"):
            on_windows = self.package("windows.zip")
        with open(path, "rb") as a, open(on_windows, "rb") as b:
            self.assertEqual(a.read(), b.read(), "the package depends on the host OS")

    def test_package_options(self):
        recipe = ["/nrfutil", "pkg", "generate", "--hw-version", "52", "--application-version", "1",
                  "--application", "/b/firmware.hex", "--sd-req", "0x0100",
                  "--key-file", "/bsp/security/private.key", "/b/firmware.zip"]
        self.assertEqual(dfu.package_options(recipe), {
            "hw_version": 52, "app_version": 1, "sd_req": [0x0100],
            "key_file": "/bsp/security/private.key"})
        with self.assertRaises(dfu.DfuError):
            dfu.package_options(recipe[:-1] + ["--bootloader-version", "2", recipe[-1]])
        with self.assertRaises(dfu.DfuError):
            dfu.package_options(recipe[:3] + recipe[5:])  # no --hw-version


class Nrf52Uploads(fakeserial.LinkVariants):
    """The upload tests; a subclass picks the link they run on."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.key_path = os.path.join(self.tmp, "private.key")
        with open(self.key_path, "w") as f:
            f.write(sec1_pem(RFC6979_KEY))
        self.public = dfu._scalar_mult(RFC6979_KEY, dfu._G)
        # The image of Nrf52DfuTest: 0x1008 bytes, so two data objects.
        self.hex_path = os.path.join(self.tmp, "firmware.hex")
        app = bytes(bytearray(range(256))) * 9 + b"\x01\x02\x03"
        with open(self.hex_path, "w") as f:
            f.write(hex_records({0x0: b"\xaa" * 32, 0x26000: app, 0x27000: b"\x55" * 6,
                                 0x10001014: b"\x00\xf0\x0f\x00"}))
        self.zip_path = os.path.join(self.tmp, "firmware.zip")
        dfu.make_package(self.hex_path, self.zip_path, self.key_path, [0x0100], 52, 1)
        self.image_size = len(dfu.application_image(self.hex_path))
        self.assertGreater(self.image_size, 4096)
        for name, value in (("CONNECT_DELAY", 0.1), ("PORT_POLL", 0.05)):
            patcher = mock.patch.object(dfu, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # The port list holds the in-memory ports only, never the host's.
        patcher = mock.patch("serial.tools.list_ports.comports", fakeserial.comports)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_upload(self, link, board_options, zip_path=None, hwids=(("0x1915", "0x521F"),)):
        boot = FakeBootloader(link, self.public, **board_options)
        boot.start()
        lines, error = [], None
        try:
            dfu.upload(zip_path or self.zip_path, link.port, log=lines.append, hwids=hwids)
        except dfu.DfuError as exc:
            error = exc
        finally:
            if error is None:
                boot.join(2)  # the bootloader records the image after its last answer
            boot.stop = True
            boot.join(2)
            link.close()
        self.assertIsNone(boot.error)
        return error, boot, lines

    def upload(self, **board_options):
        error, boot, lines = self.run_upload(self.make_link(**RAK4631), board_options)
        self.record(boot.heard, lambda: self.run_upload(
            self.make_link(memory=True, **RAK4631), board_options)[1].heard)
        return error, boot, lines

    def test_serial_upload(self):
        for mtu in (131, 64):
            error, boot, lines = self.upload(mtu=mtu)
            self.assertIsNone(error)
            self.assertEqual(boot.events, ["at+boot", "init packet", "image %d bytes" % self.image_size])
            self.assertIn("Device programmed.", lines)
            self.assertFalse([line for line in lines if line.startswith("Bootloader on")])
            heard = [what for what, _ in boot.heard]
            self.assertEqual(heard[:7], ["at", "at+boot", "ping", "set PRN", "MTU", "select", "create"])
            self.assertEqual(heard[-1], "execute")
            self.assertEqual(set(baud for _, baud in boot.heard), {dfu.BAUDRATE})

    def test_serial_upload_rejected(self):
        error, _, _ = self.upload(reject_with=0x05)
        self.assertRegex(str(error), "refuses downgrades")


@unittest.skipUnless(HAVE_PYSERIAL, "needs pyserial")
class Nrf52UploadMemoryTest(Nrf52Uploads, unittest.TestCase):
    memory = True

    def test_bootloader_on_another_port(self):
        # The board leaves COM5 on at+boot, and the bootloader comes back as
        # COM7 with the same USB ids.
        error, boot, lines = self.run_upload(self.make_link(**RAK4631), {"renames": ["COM7"]})
        self.assertIsNone(error)
        self.assertEqual(boot.events, ["at+boot", "init packet", "image %d bytes" % self.image_size])
        self.assertIn("Bootloader on fake://COM7 (was fake://COM5)", lines)
        self.assertIn("Sending application (%d bytes) to the bootloader on fake://COM7"
                      % self.image_size, lines)

    def test_port_followed_across_images(self):
        # Two images: the bootloader restarts after the first, and comes back
        # under a new name each time. After the first image it leaves the bus
        # 0.3 s after its last answer and is back 0.2 s later, both well
        # before the uploader looks.
        patcher = mock.patch.object(dfu, "CONNECT_DELAY", 1.0)
        patcher.start()
        self.addCleanup(patcher.stop)
        with zipfile.ZipFile(self.zip_path) as z:
            dat, image = z.read("firmware.dat"), z.read("firmware.bin")
        zip_path = os.path.join(self.tmp, "two.zip")
        with zipfile.ZipFile(zip_path, "w") as z:
            z.writestr("manifest.json", json.dumps({"manifest": {
                "softdevice": {"bin_file": "sd.bin", "dat_file": "sd.dat"},
                "application": {"bin_file": "app.bin", "dat_file": "app.dat"}}}))
            for name, data in (("sd.dat", dat), ("sd.bin", image), ("app.dat", dat), ("app.bin", image)):
                z.writestr(name, data)
        error, boot, lines = self.run_upload(self.make_link(**RAK4631),
                                             {"images": 2, "renames": ["COM7", "COM8"]},
                                             zip_path=zip_path)
        self.assertIsNone(error)
        self.assertEqual(boot.events, ["at+boot", "init packet", "image %d bytes" % self.image_size,
                                       "init packet", "image %d bytes" % self.image_size])
        self.assertEqual([line for line in lines if line.startswith(("Bootloader", "Sending"))], [
            "Bootloader on fake://COM7 (was fake://COM5)",
            "Sending softdevice (%d bytes) to the bootloader on fake://COM7" % self.image_size,
            "Bootloader on fake://COM8 (was fake://COM7)",
            "Sending application (%d bytes) to the bootloader on fake://COM8" % self.image_size])

    def test_port_held_by_another_program(self):
        # The in-memory port refuses a second open, as Windows does.
        link = self.make_link(**RAK4631)
        monitor = serial.serial_for_url(link.port)
        with mock.patch.object(dfu.rui3_serial, "ACCESS_GRACE", 0.3):
            try:
                error, boot, _ = self.run_upload(link, {})
            finally:
                monitor.close()
        self.assertIn("another program, such as a serial monitor, may be holding it", str(error))
        self.assertEqual(boot.events, [])

    def test_bootloader_port_busy_for_a_moment(self):
        # Windows lists a port before it can be opened: the first opens of
        # the bootloader's port are refused, then it opens.
        link = self.make_link(**RAK4631)
        refused = serial.SerialException(
            "could not open port 'fake://COM5': PermissionError(13, 'Access is denied.', None, 5)")
        boot = FakeBootloader(link, self.public)
        real_plug = link.plug

        def plug(name=None):
            link.open_errors.extend([refused, refused])
            real_plug(name)
        link.plug = plug
        boot.start()
        try:
            dfu.upload(self.zip_path, link.port, log=lambda _: None, hwids=["1915:521F"])
        finally:
            boot.stop = True
            boot.join(2)
            link.close()
        self.assertIsNone(boot.error)
        self.assertEqual(boot.events, ["at+boot", "init packet", "image %d bytes" % self.image_size])
        self.assertEqual(link.open_errors, [])


@unittest.skipUnless(HAVE_PTY, "needs pyserial and a POSIX pty")
class Nrf52UploadPtyTest(Nrf52Uploads, unittest.TestCase):
    memory = False


def listing(*ports):
    """A comports() result: (device, (vid, pid)) or a bare device name."""
    out = []
    for port in ports:
        device, ids = port if isinstance(port, tuple) else (port, (None, None))
        out.append(fakeserial.port_info(device, ids[0], ids[1]))
    return out


@unittest.skipUnless(HAVE_PYSERIAL, "needs pyserial")
class Nrf52PortTrackingTest(unittest.TestCase):
    """wait_for_bootloader_port() with scripted port lists: each look at the
    ports takes the next list, and the last one stays."""

    APP = ("COM5", (0x1915, 0x521F))
    BOOT = ("COM7", (0x1915, 0x521F))
    OTHER_BOOT = ("COM8", (0x1915, 0x521F))
    ADAPTER = ("COM9", (0x1A86, 0x7523))

    def setUp(self):
        for name, value in (("CONNECT_DELAY", 0.05), ("PORT_POLL", 0.01)):
            patcher = mock.patch.object(dfu, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def wait(self, *listings, **options):
        script = list(listings)
        looks = []

        def comports():
            looks.append(time.time())
            return script.pop(0) if len(script) > 1 else script[0]
        before = dict((p.device, (p.vid, p.pid, p.serial_number)) for p in listing(self.APP))
        with mock.patch("serial.tools.list_ports.comports", comports):
            start = time.time()
            try:
                return dfu.wait_for_bootloader_port(
                    "COM5", before, options.get("hwids", [["0x1915", "0x521F"]]),
                    timeout=options.get("timeout", 0.3))
            finally:
                self.elapsed = time.time() - start
                self.looks = len(looks)

    def test_same_name(self):
        # Right after CONNECT_DELAY, far from the timeout.
        self.assertEqual(self.wait(listing(self.APP), timeout=5), "COM5")
        self.assertLess(self.elapsed, 1)

    def test_disconnect_then_reconnect(self):
        self.assertEqual(self.wait(listing(self.APP), listing(), listing(), listing(), listing(),
                                   listing(), listing(), listing(), listing(self.APP), timeout=5),
                         "COM5")
        self.assertGreaterEqual(self.looks, 9)

    def test_same_name_wins_over_a_new_matching_port(self):
        self.assertEqual(self.wait(listing(self.APP, self.BOOT)), "COM5")

    def test_new_name_with_the_board_ids(self):
        self.assertEqual(self.wait(listing(), listing(self.BOOT)), "COM7")
        self.assertEqual(self.wait(listing(), listing(self.BOOT), hwids=["1915:521F"]), "COM7")

    def test_two_new_ports_one_matching(self):
        self.assertEqual(self.wait(listing(), listing(self.ADAPTER, self.BOOT)), "COM7")

    def test_unrelated_new_port_is_never_chosen(self):
        with self.assertRaises(dfu.DfuError) as caught:
            self.wait(listing(), listing(self.ADAPTER))
        self.assertEqual(str(caught.exception),
                         "COM5 did not come back after restarting into the bootloader. New ports: "
                         "COM9 (1A86:7523); none has the board's USB ids (1915:521F). If the "
                         "bootloader is on one of them, set upload_port to it")

    def test_new_port_without_known_ids(self):
        with self.assertRaisesRegex(dfu.DfuError, r"New ports: COM7 \(1915:521F\); the board's USB "
                                                  r"ids are not known"):
            self.wait(listing(), listing(self.BOOT), hwids=None)

    def test_two_matching_ports(self):
        with self.assertRaises(dfu.DfuError) as caught:
            self.wait(listing(), listing(self.BOOT, self.OTHER_BOOT, self.ADAPTER), timeout=5)
        self.assertEqual(str(caught.exception),
                         "COM5 did not come back after restarting into the bootloader, and 2 new "
                         "ports have the board's USB ids: COM7 (1915:521F), COM8 (1915:521F). Set "
                         "upload_port to the bootloader's port")
        self.assertLess(self.elapsed, 1)

    def test_timeout(self):
        with self.assertRaises(dfu.DfuError) as caught:
            self.wait(listing())
        self.assertEqual(str(caught.exception),
                         "COM5 did not come back after restarting into the bootloader")
        self.assertGreaterEqual(self.elapsed, dfu.CONNECT_DELAY + 0.3)

    def test_url_is_taken_as_given(self):
        # A pyserial URL is not in the OS's port list: open_port() waits for it.
        with mock.patch("serial.tools.list_ports.comports", lambda: []):
            self.assertEqual(dfu.wait_for_bootloader_port("spy://COM5?file=log.txt", {}, None),
                             "spy://COM5?file=log.txt")

    def test_usb_ids(self):
        self.assertEqual(dfu.usb_ids([["0x1915", "0x521F"], "1A86:7523", (0x239A, 0x8029)]),
                         {(0x1915, 0x521F), (0x1A86, 0x7523), (0x239A, 0x8029)})
        self.assertEqual(dfu.usb_ids(None), set())

    def test_cli_hwid(self):
        with mock.patch.object(dfu, "upload") as upload:
            self.assertEqual(dfu.main(["upload", "--port", "COM5", "--hwid", "1915:521F",
                                       "--hwid", "239A:8029", "app.zip"]), 0)
        upload.assert_called_once_with("app.zip", "COM5", request_bootloader=True,
                                       hwids=["1915:521F", "239A:8029"])
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            dfu.main(["upload", "--port", "COM5", "--hwid", "1915", "app.zip"])


if __name__ == "__main__":
    unittest.main()

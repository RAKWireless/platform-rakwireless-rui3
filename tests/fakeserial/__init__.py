"""
Simulated serial links for the upload tests: in-memory ports that need no
pseudo-terminal, so the tests also run on Windows.

The uploaders open ports with pyserial. On POSIX the tests can hand them a
pseudo-terminal, but Windows has none. Once install() has registered this
package with pyserial, the uploaders open "fake://<name>" instead, an
in-memory port (protocol_fake.py) whose other end a simulated board holds
through a MemoryLink. A port listed by comports() can be unplugged and
plugged back, under the same name or another one, as a board that restarts
into its bootloader leaves the USB bus and comes back.

A simulated board talks to either kind of link the same way:

    link.port                       the name the uploader opens
    link.read(size, timeout)        (data, baud); (b"", None) after timeout
    link.write(data)
    link.unplug(), link.plug(name)  leave the bus and come back (in memory only)
    link.close()

Each byte comes with the baud rate it was sent at. The in-memory port tags a
byte with the rate the uploader had set when it wrote it, which is what a
board listening at one rate cares about. A pseudo-terminal can only report
the rate set when the board reads the byte; the tests compare what boards
hear on both links (see Recorder and LinkVariants), so the two must agree.

Like Windows, the in-memory port refuses a second open while one is open.
"""

import collections
import os
import re
import threading
import time

try:
    import termios
    HAVE_PTY = hasattr(os, "openpty")
except ImportError:  # Windows
    termios = None
    HAVE_PTY = False

SCHEME = "fake://"

_ports = {}
_ports_lock = threading.Lock()


def install():
    """Register fake:// URLs with pyserial."""
    import serial
    if __name__ not in serial.protocol_handler_packages:
        serial.protocol_handler_packages.append(__name__)


def comports():
    """The plugged-in in-memory ports, as serial.tools.list_ports.comports()
    lists ports (patch it with this)."""
    with _ports_lock:
        ports = sorted(_ports.values(), key=lambda p: p.name)
    out = []
    for port in ports:
        if port.plugged:
            out.append(port_info(SCHEME + port.name, port.vid, port.pid, port.serial_number))
    return out


def port_info(device, vid=None, pid=None, serial_number=None):
    """A serial.tools.list_ports ListPortInfo for `device`."""
    from serial.tools.list_ports_common import ListPortInfo
    try:
        info = ListPortInfo(device, skip_link_detection=True)
    except TypeError:  # pyserial before 3.5
        info = ListPortInfo(device)
    info.vid, info.pid, info.serial_number = vid, pid, serial_number
    return info


def lookup(name):
    """The in-memory port called `name`, or None."""
    with _ports_lock:
        return _ports.get(name)


def _disconnected():
    from serial import SerialException
    # pyserial's words for a USB device that went away under an open port.
    return SerialException("device reports readiness to read but returned no data "
                           "(device disconnected or multiple access on port?)")


class _Port(object):
    """Both ends of one in-memory port."""

    def __init__(self, name, vid, pid, serial_number):
        self.name, self.vid, self.pid, self.serial_number = name, vid, pid, serial_number
        self.plugged = True
        self.cond = threading.Condition()
        self.to_board = collections.deque()  # (byte, baud)
        self.to_host = bytearray()
        self.host = None  # the pyserial object that has the port open
        self.open_errors = []  # raised by the next opens, one each

    # -- uploader's end (protocol_fake.Serial) ---------------------------
    def attach(self, owner, url):
        from serial import SerialException
        with self.cond:
            if not self.plugged:
                # pyserial on POSIX, for a device node that is not there.
                raise SerialException(2, "could not open port %s: [Errno 2] No such file or "
                                         "directory: %r" % (url, url))
            if self.open_errors:
                raise self.open_errors.pop(0)
            if self.host is not None:
                # pyserial on Windows, for a port another program holds.
                raise SerialException("could not open port %r: PermissionError(13, 'Access is "
                                      "denied.', None, 5)" % url)
            self.host = owner
            del self.to_host[:]

    def detach(self, owner):
        with self.cond:
            if self.host is owner:
                self.host = None
            self.cond.notify_all()

    def _check(self, owner):
        if self.host is not owner:
            raise _disconnected()

    def host_write(self, owner, data, baud):
        with self.cond:
            self._check(owner)
            self.to_board.extend((byte, baud) for byte in bytearray(data))
            self.cond.notify_all()

    def host_read(self, owner, size, timeout):
        deadline = None if timeout is None else time.time() + timeout
        with self.cond:
            while True:
                self._check(owner)
                if len(self.to_host) >= size:
                    break
                if deadline is None:
                    self.cond.wait()
                    continue
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                self.cond.wait(remaining)
            data = bytes(self.to_host[:size])
            del self.to_host[:size]
            return data

    def host_waiting(self, owner):
        with self.cond:
            self._check(owner)
            return len(self.to_host)

    def host_reset_input(self, owner):
        with self.cond:
            self._check(owner)
            del self.to_host[:]

    # -- board's end (MemoryLink) ----------------------------------------
    def board_read(self, size, timeout):
        deadline = time.time() + timeout
        with self.cond:
            while not self.to_board:
                remaining = deadline - time.time()
                if remaining <= 0:
                    return b"", None
                self.cond.wait(remaining)
            # Only bytes sent at one rate: a board hears each rate apart.
            baud = self.to_board[0][1]
            data = bytearray()
            while self.to_board and len(data) < size and self.to_board[0][1] == baud:
                data.append(self.to_board.popleft()[0])
            return bytes(data), baud

    def board_write(self, data):
        with self.cond:
            # What a board sends while no program has the port open is lost.
            if self.host is not None:
                self.to_host += data
                self.cond.notify_all()

    def unplug(self):
        with self.cond:
            self.plugged = False
            self.host = None
            self.to_board.clear()
            del self.to_host[:]
            self.cond.notify_all()


class MemoryLink(object):
    """The board's end of an in-memory port, listed as fake://<name>."""

    def __init__(self, name, vid=None, pid=None, serial_number=None):
        install()
        self._port = _Port(name, vid, pid, serial_number)
        with _ports_lock:
            if name in _ports:
                raise ValueError("fake port %s already exists" % name)
            _ports[name] = self._port

    @property
    def port(self):
        return SCHEME + self._port.name

    @property
    def open_errors(self):
        """Errors the uploader's next opens raise, one per open."""
        return self._port.open_errors

    def read(self, size, timeout):
        return self._port.board_read(size, timeout)

    def write(self, data):
        self._port.board_write(bytes(data))

    def unplug(self):
        """Leave the bus: the port disappears from comports() and the
        uploader's open port stops working."""
        self._port.unplug()

    def plug(self, name=None):
        """Come back, under another name if given."""
        with _ports_lock:
            if name and name != self._port.name:
                if name in _ports:
                    raise ValueError("fake port %s already exists" % name)
                del _ports[self._port.name]
                self._port.name = name
                _ports[name] = self._port
            self._port.plugged = True

    def close(self):
        self._port.unplug()
        with _ports_lock:
            if _ports.get(self._port.name) is self._port:
                del _ports[self._port.name]


def _termios_rates():
    rates = {}
    for name in dir(termios):
        if re.match(r"^B\d+$", name):
            rates[getattr(termios, name)] = int(name[1:])
    return rates


class PtyLink(object):
    """The board's end of a pseudo-terminal (POSIX only). It cannot leave the
    bus: unplug() and plug() do nothing."""

    def __init__(self):
        self.fd, self._slave = os.openpty()
        self.port = os.ttyname(self._slave)
        self._rates = _termios_rates()

    def read(self, size, timeout):
        import select
        if not select.select([self.fd], [], [], timeout)[0]:
            return b"", None
        try:
            data = os.read(self.fd, size)
        except OSError:
            return b"", None
        # The master's terminal settings are the slave's, as the uploader set
        # them; older C libraries report a rate as its B constant.
        speed = termios.tcgetattr(self.fd)[5]
        return data, self._rates.get(speed)

    def write(self, data):
        os.write(self.fd, bytes(data))

    def unplug(self):
        pass

    def plug(self, name=None):
        pass

    def close(self):
        os.close(self._slave)
        os.close(self.fd)


class Recorder(object):
    """What a board heard, in order: each line with the rate it was sent at
    (a change of rate ends a line), and events the board names, such as the
    requests of a binary protocol. Bytes the board drops are recorded too, so
    the record does not depend on how fast the board was."""

    def __init__(self):
        self.heard = []
        self._line, self._baud = bytearray(), None

    def feed(self, data, baud):
        for byte in bytearray(data):
            if self._line and baud != self._baud:
                self._flush()
            self._baud = baud
            if byte in (0x0D, 0x0A):
                self._flush()
            else:
                self._line.append(byte)

    def event(self, what, baud):
        self._flush()
        self.heard.append((what, baud))

    def _flush(self):
        if self._line:
            self.heard.append((self._line.decode("latin-1"), self._baud))
        self._line = bytearray()


class LinkVariants(object):
    """Mixin for an upload test class that runs on one kind of link.

    A subclass sets `memory`, makes its links with make_link(), and calls
    record() after each upload with what the board heard. The memory variant
    keeps the record; the pty variant of the same test asserts that its board
    heard the same, running the memory upload itself if it has not run yet in
    this process, so the comparison does not depend on the order tests run in.
    """

    memory = True
    _recorded = {}

    def make_link(self, memory=None, name="COM5", **ids):
        if self.memory if memory is None else memory:
            return MemoryLink(name, **ids)
        return PtyLink()

    def record(self, heard, rerun_on_memory):
        """rerun_on_memory(): the same upload on a memory link, returning what
        the board heard there."""
        count = self.__dict__.get("_uploads", 0)
        self._uploads = count + 1
        key = (type(self).__module__, self._testMethodName, count)
        if self.memory:
            LinkVariants._recorded[key] = list(heard)
            return
        expected = LinkVariants._recorded.get(key)
        if expected is None:
            expected = list(rerun_on_memory())
        self.assertEqual(list(heard), expected,
                         "the board heard other commands or rates on the pty than in memory")

"""
Serial ports for the RUI3 uploaders: opening them, and saying clearly why one
could not be opened.

The three uploaders open the board's port with open_port(). It opens with
pyserial's serial_for_url(), which handles a device name (COM5, /dev/ttyACM0)
exactly as serial.Serial() does, and also takes pyserial's URLs: for instance
spy://COM5?file=trace.txt logs the traffic to a file, and rfc2217://host:port
reaches a port shared over the network.

Opening a port can fail for a while for reasons that go away by themselves,
so two kinds of failure are retried:

* The port is not there (yet). A board that restarts into its bootloader
  leaves the USB bus and comes back, and the OS takes a moment to set the
  device up again. This is retried until the caller's deadline.
* Access is refused. Windows lists a port before it can be opened, and on
  Linux udev may set a new device node's group a moment after the node
  appears. But Windows also refuses a port that another program holds (a
  serial monitor) with the same "access denied", and nothing in the error
  tells the two cases apart. So this is retried for ACCESS_GRACE only and then
  reported: a held port must not make the user wait out the whole deadline.

open_error() turns pyserial's errors into messages that name the likely
cause, and snapshot() lists the ports present with their USB ids.
several_ports() stops an upload without upload_port when more than one port
has the board's USB ids. pyserial is imported only when a port is opened or
listed, so the build can import this module without it.
"""

import errno
import re
import time

# Seconds a port that refuses access is retried, from the first refusal.
ACCESS_GRACE = 2.0
# Seconds between attempts to open a port.
RETRY_INTERVAL = 0.2

NOT_FOUND = "not found"
# Held by another program, or not ready yet: on Windows the error is the same.
IN_USE = "in use"
NO_PERMISSION = "no permission"
OTHER = "other"

# POSIX: pyserial raises SerialException(errno, message).
_NOT_FOUND_ERRNOS = (errno.ENOENT, errno.ENXIO, errno.ENODEV)
# EBUSY: another program opened the port for exclusive use (TIOCEXCL).
# EAGAIN: pyserial's own exclusive lock (exclusive=True) is held elsewhere.
_IN_USE_ERRNOS = (errno.EBUSY, errno.EAGAIN)

# Windows: pyserial raises SerialException with a single message that quotes
# the OSError, e.g. "could not open port 'COM5': PermissionError(13, 'Access
# is denied.', None, 5)". The text in quotes is in the system's language, so
# the Windows error code at the end is what tells the cases apart.
_WINDOWS_ERROR = re.compile(r"\b\w+Error\((?:-?\d+|None), .*, None, (\d+)\)")
# ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND.
_WINDOWS_NOT_FOUND = (2, 3)
# ERROR_ACCESS_DENIED; ERROR_GEN_FAILURE ("a device attached to the system is
# not functioning"), which USB serial drivers report for a device that is not
# ready; ERROR_SHARING_VIOLATION.
_WINDOWS_IN_USE = (5, 31, 32)


class PortError(Exception):
    """A port that could not be opened; the message says why and what to do."""


def _serial():
    try:
        import serial  # noqa: F401
        import serial.tools.list_ports  # noqa: F401
    except ImportError:
        raise PortError("uploading needs pyserial (pip install pyserial)")
    return serial


def _windows_kind(code):
    if code in _WINDOWS_NOT_FOUND:
        return NOT_FOUND
    if code in _WINDOWS_IN_USE:
        return IN_USE
    return OTHER


def error_kind(exc):
    """NOT_FOUND, IN_USE, NO_PERMISSION or OTHER for an error opening a port."""
    if getattr(exc, "winerror", None) is not None:
        return _windows_kind(exc.winerror)
    code = getattr(exc, "errno", None)
    if code in _NOT_FOUND_ERRNOS:
        return NOT_FOUND
    if code in _IN_USE_ERRNOS:
        return IN_USE
    if code == errno.EACCES:
        return NO_PERMISSION
    text = str(exc)
    match = _WINDOWS_ERROR.search(text)
    if match:
        return _windows_kind(int(match.group(1)))
    if "PermissionError(" in text or "Access is denied" in text:
        return IN_USE
    if "FileNotFoundError(" in text:
        return NOT_FOUND
    return OTHER


def _detail(exc):
    """pyserial's own message, without the "[Errno N]" that str() adds."""
    if exc.args and isinstance(exc.args[-1], str):
        return exc.args[-1]
    return str(exc)


def describe_ports(ports):
    """"COM3 (1915:521F), COM4 (1A86:7523)" for a snapshot()."""
    out = []
    for device in sorted(ports):
        vid, pid = ports[device][:2]
        if vid is not None and pid is not None:
            out.append("%s (%04X:%04X)" % (device, vid, pid))
        else:
            out.append(device)
    return ", ".join(out)


def usb_ids(hwids):
    """{(vid, pid)} from PlatformIO's build.hwids ([["0x1915", "0x521F"]]) or
    from "1915:521F" strings."""
    ids = set()
    for item in hwids or ():
        vid, pid = item.split(":") if isinstance(item, str) else item
        ids.add(tuple(v if isinstance(v, int) else int(v, 16) for v in (vid, pid)))
    return ids


def several_ports(ports, hwids, board, env_name):
    """The message that stops an upload without upload_port when more than one
    port in `ports` (a snapshot()) has the board's USB ids (`hwids`); None when
    at most one has them.

    PlatformIO would take the first of them. Boards with the same USB serial
    chip have the same ids (the RAK3172 and RAK11720 boards, for one), so it
    could pick another board, and the upload would go to a board it was not
    built for.
    """
    ids = usb_ids(hwids)
    matching = sorted(device for device, info in ports.items() if tuple(info[:2]) in ids)
    if len(matching) < 2:
        return None
    listed = []
    for device in matching:
        vid, pid, serial_number = ports[device][:3]
        listed.append("%s (%04X:%04X%s)" % (
            device, vid, pid, ", serial number %s" % serial_number if serial_number else ""))
    return ("%d serial ports have the USB ids of the %s board: %s. Other boards can have the "
            "same ids, so which of them to flash is not known. Set upload_port to the right "
            "one, for example upload_port = %s under [env:%s] in platformio.ini, "
            "--upload-port %s with "
            "pio run -t upload, or the port button in the PlatformIO IDE's status bar. "
            "Or connect only that board."
            % (len(matching), board, ", ".join(listed), matching[0], env_name, matching[0]))


def open_error(port, exc):
    """A message for `exc`, raised while opening `port`, naming the likely cause."""
    kind = error_kind(exc)
    if kind == IN_USE:
        return ("%s could not be opened: another program, such as a serial monitor, may be "
                "holding it. Close it and try again. (%s)" % (port, _detail(exc)))
    if kind == NO_PERMISSION:
        return ("%s could not be opened: permission denied. On Linux the user needs to be in "
                "the group that owns the port (usually dialout, or uucp on Arch Linux), and "
                "to log in again after joining it. (%s)" % (port, _detail(exc)))
    if kind == NOT_FOUND:
        try:
            present = describe_ports(snapshot())
        except Exception:  # the message must not fail over the list
            present = None
        if present:
            return "%s was not found; is the board connected? Ports present: %s." % (port, present)
        if present is not None:
            return "%s was not found; is the board connected? No serial ports are present." % port
        return "%s was not found; is the board connected?" % port
    return "%s could not be opened: %s" % (port, _detail(exc))


def open_port(port, deadline=None, **settings):
    """Open `port` (a device name or a pyserial URL) with pyserial `settings`
    (baudrate, timeout, rtscts, ...) and return it.

    deadline: the time.time() until which a port that is not there is tried
    again; None fails at once. A port that refuses access is tried again for
    ACCESS_GRACE, whatever the deadline. Raises PortError with the message
    from open_error().
    """
    serial = _serial()
    refused_since = None
    while True:
        try:
            return serial.serial_for_url(port, **settings)
        except (serial.SerialException, OSError, ValueError) as exc:
            kind = error_kind(exc)
            now = time.time()
            if kind == NOT_FOUND:
                again = deadline is not None and now < deadline
            elif kind in (IN_USE, NO_PERMISSION):
                if refused_since is None:
                    refused_since = now
                again = now < refused_since + ACCESS_GRACE
            else:
                again = False
            if not again:
                raise PortError(open_error(port, exc))
        time.sleep(RETRY_INTERVAL)


def snapshot():
    """{device: (vid, pid, serial_number)} for every serial port the OS lists;
    vid, pid and serial_number are None for a port that is not on USB."""
    serial = _serial()
    return dict((p.device, (p.vid, p.pid, p.serial_number))
                for p in serial.tools.list_ports.comports())

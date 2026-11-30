"""
pyserial's handler for fake://<name> URLs: the uploader's end of an
in-memory port (see the package's docstring). pyserial imports it once
fakeserial.install() has added the package to
serial.protocol_handler_packages. Modelled on pyserial's protocol_loop.py.
"""

import numbers

from serial.serialutil import PortNotOpenError, SerialBase, SerialException, to_bytes

from . import SCHEME, lookup


class Serial(SerialBase):
    """An open fake:// port. Bytes written carry the baud rate set at the time."""

    def __init__(self, *args, **kwargs):
        self._link = None
        super(Serial, self).__init__(*args, **kwargs)

    def open(self):
        if self.is_open:
            raise SerialException("Port is already open.")
        if self._port is None:
            raise SerialException("Port must be configured before it can be used.")
        url = self._port
        if not url.lower().startswith(SCHEME):
            raise SerialException("expected a %s<name> URL, not %r" % (SCHEME, url))
        link = lookup(url[len(SCHEME):])
        if link is None:
            # pyserial on POSIX, for a device node that is not there.
            raise SerialException(2, "could not open port %s: [Errno 2] No such file or "
                                     "directory: %r" % (url, url))
        link.attach(self, url)
        self._link = link
        try:
            self._reconfigure_port()
        except Exception:
            link.detach(self)
            self._link = None
            raise
        self.is_open = True

    def close(self):
        if self._link is not None:
            self._link.detach(self)
            self._link = None
        self.is_open = False
        super(Serial, self).close()

    def _reconfigure_port(self):
        if not isinstance(self._baudrate, numbers.Integral) or not 0 < self._baudrate < 2 ** 32:
            raise ValueError("invalid baudrate: {!r}".format(self._baudrate))

    def _need_open(self):
        if not self.is_open:
            raise PortNotOpenError()

    @property
    def in_waiting(self):
        self._need_open()
        return self._link.host_waiting(self)

    def read(self, size=1):
        self._need_open()
        return self._link.host_read(self, size, self._timeout)

    def write(self, data):
        self._need_open()
        data = to_bytes(data)
        self._link.host_write(self, data, self._baudrate)
        return len(data)

    def reset_input_buffer(self):
        self._need_open()
        self._link.host_reset_input(self)

    def reset_output_buffer(self):
        self._need_open()

    @property
    def out_waiting(self):
        self._need_open()
        return 0

    def cancel_read(self):
        pass

    def cancel_write(self):
        pass

    def _update_break_state(self):
        pass

    def _update_rts_state(self):
        pass

    def _update_dtr_state(self):
        pass

    @property
    def cts(self):
        return True

    @property
    def dsr(self):
        return True

    @property
    def ri(self):
        return False

    @property
    def cd(self):
        return True

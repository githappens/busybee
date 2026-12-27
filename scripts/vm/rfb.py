"""A guest's display and keyboard, over the VNC server Tart runs for it.

`tart run --vnc-experimental` serves the display from the host, not from the
guest, so it answers from the firmware on, without command access. This is the
small part of RFB 3.8 (RFC 6143) the lab needs: password login, one full frame
in raw encoding, and key events.
"""
import re
import socket
import struct
import time
from urllib.parse import unquote

from Crypto.Cipher import DES
from PIL import Image

URL = re.compile(r"vnc://:([^@\s]+)@([0-9.]+):(\d+)")
TIMEOUT_S = 20
# Raw pixels, and the DesktopSize notice: the Virtualization framework's server
# aborts, taking the guest with it, for a client that does not accept that one.
RAW, DESKTOP_SIZE = 0, -223
# 32 bits per pixel, depth 24, little-endian, true colour, B G R X in memory.
PIXELS = struct.pack(">BBBBHHHBBB3x", 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
SHIFT, RETURN = 0xFFE1, 0xFF0D
SHIFTED = '~!@#$%^&*()_+{}|:"<>?'
# Between key events; without it the guest drops characters.
KEY_DELAY_S = 0.02


class RfbError(RuntimeError):
    pass


def endpoint(text):
    """The newest server `tart run` announced in its output, or None."""
    found = URL.findall(text)
    if not found:
        return None
    password, host, port = found[-1]
    return unquote(password), host, int(port)


class Display:
    def __init__(self, password, host, port, timeout=TIMEOUT_S):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        try:
            self._login(password)
        except (OSError, struct.error) as err:
            self.sock.close()
            raise RfbError(f"the display server ended the login: {err}") from err
        except RfbError:
            self.sock.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.sock.close()

    def _read(self, count):
        data = bytearray()
        while len(data) < count:
            chunk = self.sock.recv(min(count - len(data), 1 << 20))
            if not chunk:
                raise RfbError("the display server closed the connection")
            data += chunk
        return bytes(data)

    def _unpack(self, layout):
        return struct.unpack(layout, self._read(struct.calcsize(layout)))

    def _login(self, password):
        if not self._read(12).startswith(b"RFB 003."):
            raise RfbError("not a display server")
        self.sock.sendall(b"RFB 003.008\n")
        offered = self._read(self._unpack(">B")[0])
        if 2 not in offered:
            raise RfbError(f"the display server offers no password login: {list(offered)}")
        self.sock.sendall(b"\x02")
        # VNC authentication takes each key byte with its bits reversed.
        key = bytes(int(f"{b:08b}"[::-1], 2) for b in password.encode()[:8].ljust(8, b"\0"))
        self.sock.sendall(DES.new(key, DES.MODE_ECB).encrypt(self._read(16)))
        if self._unpack(">I")[0] != 0:
            raise RfbError("the display server refused the password")
        self.sock.sendall(b"\x01")  # shared
        self.width, self.height = self._unpack(">HH")
        self._read(16)
        self._read(self._unpack(">I")[0])
        self.sock.sendall(b"\0\0\0\0" + PIXELS + struct.pack(">BxHii", 2, 2, RAW, DESKTOP_SIZE))

    def _request(self):
        """Ask for the whole display; returns the image to fill and the pixels it needs."""
        self.sock.sendall(struct.pack(">BBHHHH", 3, 0, 0, 0, self.width, self.height))
        return Image.new("RGB", (self.width, self.height)), self.width * self.height

    def frame(self):
        """The whole display as an image, at the size it has when it is complete."""
        image, needed = self._request()
        while needed > 0:
            kind = self._unpack(">B")[0]
            if kind == 2:  # bell
                continue
            if kind == 3:  # clipboard
                self._read(self._unpack(">3xI")[0])
                continue
            if kind != 0:
                raise RfbError(f"unexpected display message {kind}")
            for _ in range(self._unpack(">xH")[0]):
                x, y, w, h, encoding = self._unpack(">HHHHi")
                if encoding == DESKTOP_SIZE:
                    self.width, self.height = w, h
                    image, needed = self._request()
                elif encoding != RAW:
                    raise RfbError(f"unexpected display encoding {encoding}")
                elif w and h:
                    image.paste(Image.frombuffer("RGB", (w, h), self._read(w * h * 4), "raw", "BGRX", 0, 1), (x, y))
                    needed -= w * h
        return image

    def _key(self, symbol, down):
        self.sock.sendall(struct.pack(">BBxxI", 4, down, symbol))
        time.sleep(KEY_DELAY_S)

    def type_text(self, text):
        for ch in text:
            if ch != "\n" and not " " <= ch <= "~":
                raise ValueError(f"cannot type {ch!r} on the guest console")
        for ch in text:
            symbol = RETURN if ch == "\n" else ord(ch)
            shifted = ch.isupper() or ch in SHIFTED
            if shifted:
                self._key(SHIFT, 1)
            self._key(symbol, 1)
            self._key(symbol, 0)
            if shifted:
                self._key(SHIFT, 0)

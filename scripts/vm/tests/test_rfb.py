from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import socket
import struct
import sys
import unittest

from Crypto.Cipher import DES

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rfb


class DisplayTests(unittest.TestCase):
    @contextmanager
    def server(self, session=None):
        with socket.socket() as listener, ThreadPoolExecutor(1) as pool:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(5)
            task = pool.submit(self.serve, listener, session)
            try:
                yield listener.getsockname()
            finally:
                task.result()

    def serve(self, listener, session):
        conn, _ = listener.accept()
        with conn, conn.makefile("rb") as stream:
            conn.settimeout(5)
            version = b"RFB 003.008\n"
            conn.sendall(version)
            self.assertEqual(stream.read(12), version)
            conn.sendall(b"\x01\x02")
            self.assertEqual(stream.read(1), b"\x02")
            challenge = bytes(range(16))
            conn.sendall(challenge)
            # VNC key for "abc", with bits in wire order.
            expected = DES.new(bytes.fromhex("8646c60000000000"), DES.MODE_ECB).encrypt(challenge)
            response = stream.read(16)
            if session is None:
                self.assertNotEqual(response, expected)
                conn.sendall(struct.pack(">II", 1, 0))
                return
            self.assertEqual(response, expected)
            conn.sendall(bytes(4))
            self.assertEqual(stream.read(1), b"\x01")
            pixels = struct.pack(">BBBBHHHBBB3x", 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
            conn.sendall(struct.pack(">HH", 2, 2) + pixels + struct.pack(">I", 3) + b"lab")
            self.assertEqual(stream.read(20), bytes(4) + pixels)
            self.assertEqual(struct.unpack(">BxHii", stream.read(12)), (2, 2, 0, -223))
            session(conn, stream)
            self.assertEqual(stream.read(1), b"")

    def test_password_refused(self):
        with self.server() as address, self.assertRaisesRegex(rfb.RfbError, "refused"):
            rfb.Display("wrong", *address, timeout=5)

    def test_full_frame_across_rectangles(self):
        def send(conn, stream):
            self.assertEqual(stream.read(10), struct.pack(">BBHHHH", 3, 0, 0, 0, 2, 2))
            conn.sendall(struct.pack(">BxH", 0, 2)
                         + struct.pack(">HHHHi", 1, 0, 1, 2, 0) + bytes.fromhex("ff000000 00ff0000")
                         + struct.pack(">HHHHi", 0, 0, 1, 2, 0) + bytes.fromhex("0000ff00 ffffff00"))

        with self.server(send) as address, rfb.Display("abc", *address, timeout=5) as display:
            frame = display.frame()
            self.assertEqual(frame.size, (2, 2))
            self.assertEqual(frame.tobytes(), bytes.fromhex("ff0000 0000ff ffffff 00ff00"))

    def test_resize_discards_partial_frame_and_requests_new_size(self):
        def send(conn, stream):
            self.assertEqual(stream.read(10), struct.pack(">BBHHHH", 3, 0, 0, 0, 2, 2))
            conn.sendall(struct.pack(">BxH", 0, 2)
                         + struct.pack(">HHHHi", 0, 0, 2, 1, 0) + bytes(8)
                         + struct.pack(">HHHHi", 0, 0, 3, 1, -223))
            self.assertEqual(stream.read(10), struct.pack(">BBHHHH", 3, 0, 0, 0, 3, 1))
            conn.sendall(struct.pack(">BxH", 0, 1) + struct.pack(">HHHHi", 0, 0, 3, 1, 0)
                         + bytes.fromhex("01020300") * 3)

        with self.server(send) as address, rfb.Display("abc", *address, timeout=5) as display:
            frame = display.frame()
            self.assertEqual(frame.size, (3, 1))
            self.assertEqual(frame.tobytes(), bytes.fromhex("030201") * 3)

    def test_key_events_with_shift(self):
        def keys(conn, stream):
            for symbol, down in [(97, 1), (97, 0), (0xffe1, 1), (66, 1), (66, 0), (0xffe1, 0),
                                 (0xffe1, 1), (33, 1), (33, 0), (0xffe1, 0), (0xff0d, 1), (0xff0d, 0)]:
                self.assertEqual(stream.read(8), struct.pack(">BBxxI", 4, down, symbol))

        with self.server(keys) as address, rfb.Display("abc", *address, timeout=5) as display:
            display.type_text("aB!\n")

    def test_an_untypable_character_is_refused(self):
        with self.server(lambda conn, stream: None) as address, rfb.Display("abc", *address, timeout=5) as display:
            with self.assertRaises(ValueError):
                display.type_text("oké")


if __name__ == "__main__":
    unittest.main()

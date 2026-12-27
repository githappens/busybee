"""Both ends of the relay, real fifos and processes, no VM needed."""
from contextlib import chdir
import fcntl
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import tempfile
import termios
import time
import unittest

import guests

HERE = Path(__file__).resolve().parent
BUILD = HERE.parents[2] / "build"

# A cooperating build. Hold each loan until explicitly released. The file
# lock tells the test when the build has actually died, even after a cut.
CLIENT = """
import fcntl, os, signal, sys
signal.signal(signal.SIGINT, signal.SIG_DFL)
n, key = sys.argv[1:]
fifo = os.open(os.environ['MAKEFLAGS'].split('fifo:')[1], os.O_RDWR)
with open(key, 'w') as marker:
    fcntl.flock(marker, fcntl.LOCK_EX)
    tokens = b''.join(os.read(fifo, 1) for _ in range(int(n)))
    print(os.getpid(), file=marker, flush=True)
    with open(key + '.gate') as gate:
        code = int(gate.read())
    os.write(fifo, tokens)
    if code == -1:
        with open(key + '.end') as end:
            code = int(end.read())
sys.exit(code)
"""


class RelayTests(unittest.TestCase):
    TOKENS = 6

    @classmethod
    def setUpClass(cls):
        BUILD.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=BUILD)
        cls.addClassCleanup(tmp.cleanup)
        cls.relay = Path(tmp.name) / "relay"
        subprocess.run(["cc", "-Wall", "-Wextra", "-Werror", "-O2", "-o", cls.relay, HERE / "relay.c"], check=True)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=BUILD)
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.enterContext(chdir(self.dir))  # short relative Unix socket names even in deep checkouts
        (self.dir / "client.py").write_text(CLIENT)
        self.fifo = self.dir / "jobserver"
        os.mkfifo(self.fifo)
        self.writer = os.open(self.fifo, os.O_RDWR | os.O_NONBLOCK)
        self.reader = os.open(self.fifo, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, self.writer)
        self.addCleanup(os.close, self.reader)
        os.write(self.writer, b"+" * self.TOKENS)
        self.guest = self.serve("s")

    def spawn(self, *args, **kwargs):
        proc = subprocess.Popen([self.relay, *args], cwd=self.dir, text=True, **kwargs)
        self.addCleanup(proc.communicate, timeout=15)
        self.addCleanup(proc.terminate)
        return proc

    def serve(self, name):
        guest = self.spawn("serve", "unix:" + name, stdout=subprocess.DEVNULL)
        def listening():
            self.assertIsNone(guest.poll())
            with socket.socket(socket.AF_UNIX) as probe:
                try:
                    probe.connect(name)
                    return True
                except (FileNotFoundError, ConnectionRefusedError):
                    return False
        self.until(listening)
        trip = subprocess.check_output([self.relay, "time", name], cwd=self.dir, timeout=15)
        self.assertGreaterEqual(json.loads(trip)["round_trip_ns"], 0)
        return guest

    def free(self):
        return struct.unpack("i", fcntl.ioctl(self.reader, termios.FIONREAD, b"\0" * 4))[0]

    def start(self, command, limit=4, mode="pool", name="s"):
        return self.spawn("run", name, mode, str(limit), command, stderr=subprocess.PIPE,
                          env={**os.environ, "MAKEFLAGS": f"--jobserver-auth=fifo:{self.fifo}"})

    def until(self, what):
        end = time.monotonic() + 30
        while not what():
            self.assertLess(time.monotonic(), end, "timed out waiting for " + str(what))
            time.sleep(0.01)

    def held(self, name="s", loans=3):
        os.mkfifo(self.dir / (name + ".pid.gate"))
        run = self.start(f"exec python3 client.py {loans} {name}.pid", loans + 1, name=name)
        marker = self.dir / (name + ".pid")
        self.until(lambda: marker.exists() and marker.read_text() or run.poll() is not None)
        self.assertIsNone(run.poll())
        return run

    def release(self, name="s", code=0):
        with open(self.dir / (name + ".pid.gate"), "w") as gate:
            gate.write(str(code))

    def ended(self):
        with open(self.dir / "s.pid") as marker:
            try:
                fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                return False

    def finish(self, run, code):
        err = run.communicate(timeout=30)[1]
        self.assertEqual(run.returncode, code, err)
        self.assertEqual(self.free(), self.TOKENS)
        return json.loads(err.split("relay: ")[1])

    def check_exit(self, code):
        run = self.held()
        self.assertEqual(self.free(), self.TOKENS - 3)
        self.release(code=code)
        stats = self.finish(run, code)
        self.assertTrue(stats["finished"])
        self.assertEqual(stats["most_held"], 3)
        self.assertEqual(len(stats["wait_ns"]), 3)

    def test_normal_build_returns_each_loan_once(self):
        self.check_exit(0)

    def test_failed_build_returns_each_loan_once(self):
        self.check_exit(7)

    def test_two_guests_share_and_the_pool_ends_whole(self):
        self.serve("t")
        a, b = self.held(), self.held("t")
        self.assertEqual(self.free(), 0)
        self.release()
        self.assertEqual(a.wait(timeout=30), 0)
        self.assertEqual(self.free(), 3)
        self.release("t")
        self.finish(b, 0)

    def test_surplus_returns_before_disconnect_and_only_once(self):
        os.mkfifo("s.pid.end")
        run = self.held()
        self.assertEqual(self.free(), 3)
        self.release(code=-1)
        self.until(lambda: self.free() == self.TOKENS - 1)
        self.assertFalse(self.ended())
        run.terminate()
        self.assertEqual(self.finish(run, 1)["returned_at_end"], 1)
        self.until(self.ended)

    def test_ninja_uses_one_implicit_slot_and_static_moves_no_tokens(self):
        Path("cut.ninja").write_text(
            "rule job\n  command = touch $out.started && until test -f done; do sleep 0.02; done\n"
            "build a: job\nbuild b: job\n")
        for mode, command in (("pool", guests.READY), ("static", 'ninja -f cut.ninja -j "$JOBS"')):
            with self.subTest(mode=mode):
                try:
                    run = self.start(command, 2, mode)
                    self.until(lambda: Path("a.started").exists() and Path("b.started").exists())
                    self.assertEqual(self.free(), self.TOKENS - (mode == "pool"))
                finally:
                    Path("done").touch()
                stats = self.finish(run, 0)
                self.assertEqual(stats["most_held"], int(mode == "pool"))
                for name in ("a.started", "b.started", "done"):
                    Path(name).unlink()

    def test_guest_cannot_request_more_than_vcpus_less_one(self):
        # Even a peer asking for another token after reaching the cap
        # must not be able to draw one.
        with socket.socket(socket.AF_UNIX) as server:
            server.settimeout(15)
            server.bind("peer")
            server.listen()
            run = self.start("true", 2, name="peer")
            with server.accept()[0] as peer:
                peer.settimeout(15)
                self.assertTrue(peer.recv(100).startswith(b"RUN"))
                peer.sendall(b"W")
                self.assertEqual(peer.recv(1), b"T")
                self.assertEqual(self.free(), self.TOKENS - 1)
                peer.sendall(b"W")
                self.assertEqual(peer.recv(1), b"")
            self.finish(run, 1)

    def test_disconnect_after_partial_return_restores_only_outstanding_loans(self):
        with socket.socket(socket.AF_UNIX) as server:
            server.settimeout(15)
            server.bind("peer")
            server.listen()
            run = self.start("true", 3, name="peer")
            with server.accept()[0] as peer:
                peer.settimeout(15)
                self.assertTrue(peer.recv(100).startswith(b"RUN"))
                for free in (5, 4):
                    peer.sendall(b"W")
                    self.assertEqual(peer.recv(1), b"T")
                    self.assertEqual(self.free(), free)
                peer.sendall(b"R")
                self.until(lambda: self.free() == 5)
            self.assertEqual(self.finish(run, 1)["returned_at_end"], 1)

    def test_loss_of_guest(self):
        run = self.held()
        self.assertEqual(self.free(), 3)
        # Simulate both processes disappearing with the VM.
        self.guest.kill()
        self.guest.wait(timeout=15)
        os.kill(int((self.dir / "s.pid").read_text()), signal.SIGKILL)
        self.finish(run, 1)
        self.until(self.ended)

    def test_lost_connection_ends_guest_build(self):
        os.mkfifo(self.dir / "s.pid.gate")
        with socket.socket(socket.AF_UNIX) as peer:
            peer.settimeout(15)
            peer.connect("s")
            peer.sendall(b"RUN pool 2 exec python3 client.py 1 s.pid\n")
            self.assertEqual(peer.recv(1), b"W")
            peer.sendall(b"T")
            marker = self.dir / "s.pid"
            self.until(lambda: marker.exists() and marker.read_text())
            self.assertFalse(self.ended())
        self.until(self.ended)

    def test_sigterm(self):
        self.cancel(signal.SIGTERM)

    def test_sigint(self):
        self.cancel(signal.SIGINT)

    def cancel(self, sig):
        run = self.held()
        self.assertEqual(self.free(), 3)
        run.send_signal(sig)
        self.assertFalse(self.finish(run, 1)["finished"])
        self.until(self.ended)


if __name__ == "__main__":
    unittest.main()

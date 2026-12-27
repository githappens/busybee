"""The Tart boundary.

Tart runs VMs through Apple's Virtualization framework and keeps them under
one directory, TART_HOME. The lab gives it a directory of its own inside the
state directory, so no VM, image or cache of another Tart user on the host is
ever listed, started or pruned. Within it, `query` runs only the read-only
commands preflight needs, and every method that changes a VM first checks that
the controller owns it (registry.py).

Tart has no snapshots. A baseline is a stopped VM the controller never starts
again; a reset replaces a worker with a new copy-on-write clone of it.
`fingerprint` tells whether a baseline is still the one that was validated.

A VM lives exactly as long as its `tart run` process. That process is started
in its own session, so it outlives the controller call that started it, and
its output, which names the VM's private display server, goes to a log beside
the VMs.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

import rfb

QUERY_TIMEOUT_S = 30
LIFECYCLE_TIMEOUT_S = 300
START_TIMEOUT_S = 60
# Seconds `tart stop` gives the VM process to end before it kills it.
STOP_GRACE_S = 10
# No host audio or clipboard, and no shared directory is ever attached.
ISOLATION = ("--no-audio", "--no-clipboard")
# What `tart run` says when Apple's limit of two running macOS guests is reached.
GUEST_LIMIT = "exceeds the system limit"
# What `tart stop` says of a VM whose process has already ended.
NOT_RUNNING = "is not running"


class TartError(RuntimeError):
    pass


class StartRefused(TartError):
    """`tart run` ended before its VM was up; `code` names why."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def is_read_only(args):
    args = tuple(args)
    return args in (("--version",), ("list", "--source", "local", "--format", "json")) \
        or len(args) == 4 and args[0] == "get" and args[2:] == ("--format", "json") \
        or len(args) == 4 and args[0] == "ip" and args[2] == "--wait" and args[3].isdigit()


def run(argv, timeout, env):
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env={**os.environ, **env},
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise TartError(f"tart {argv[1]}: {err}") from err
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip().splitlines()
        raise TartError(f"tart {argv[1]} exited {done.returncode}: {detail[-1] if detail else 'no output'}")
    return done.stdout


def spawn(argv, log, env):
    """`tart run`, detached; its log may name the display's password."""
    with open(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as out:
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=out, env={**os.environ, **env},
                                start_new_session=True)


class Tart:
    def __init__(self, tool, home, runner=run, owned=None, spawner=spawn, display=rfb.Display, sleep=time.sleep):
        self.tool, self.home, self.owned = tool, Path(home), owned
        self.runner, self.spawner, self.display, self.sleep = runner, spawner, display, sleep
        # Tart otherwise deletes cached images by itself to make room.
        self.env = {"TART_HOME": str(self.home), "TART_NO_AUTO_PRUNE": "1"}

    # Queries

    def query(self, args, timeout=QUERY_TIMEOUT_S):
        if not is_read_only(args):
            raise TartError(f"refusing a non-query Tart command: {' '.join(args)}")
        return self.runner([self.tool, *args], timeout=timeout, env=self.env)

    def version(self):
        return self.query(["--version"]).strip()

    def vms(self):
        """Every VM in the lab's Tart directory, by name, with its state."""
        if not (self.home / "vms").is_dir():
            return {}  # asking Tart would create the directory
        return {vm["Name"]: vm["State"]
                for vm in json.loads(self.query(["list", "--source", "local", "--format", "json"]))}

    def info(self, name):
        vm = json.loads(self.query(["get", name, "--format", "json"]))
        return {"state": vm["State"], "mac": vm["MACAddress"], "disk_mib": vm["Disk"] * 1000 ** 3 // 1024 ** 2}

    def address(self, name, deadline):
        """The VM's address, from the host's DHCP leases, once it has one."""
        while True:
            left = deadline - time.monotonic()
            try:
                return self.query(["ip", name, "--wait", str(max(0, min(20, int(left))))]).strip()
            except TartError as err:
                if left <= 0:
                    raise TartError(f"{name} got no address before the deadline: {err}") from err
                self.sleep(1)

    def fingerprint(self, name):
        """Changes whenever the VM ran or was configured: its configuration and
        firmware state, and the size and modification time of its disk."""
        vm, digest = self.home / "vms" / name, hashlib.sha256()
        try:
            for part in ("config.json", "nvram.bin"):
                digest.update(hashlib.sha256((vm / part).read_bytes()).digest())
            disk = (vm / "disk.img").stat()
        except OSError as err:
            raise TartError(f"{name} is not a complete VM: {err.strerror}") from err
        digest.update(f"{disk.st_size} {disk.st_mtime_ns}".encode())
        return f"sha256:{digest.hexdigest()}"

    # Changes

    def _require(self, name):
        if self.owned is None or not self.owned.owns(name):
            raise TartError(f"refusing to operate on {name!r}: the controller does not own it")

    def _change(self, name, args, timeout=LIFECYCLE_TIMEOUT_S):
        self._require(name)
        return self.runner([self.tool, *args], timeout=timeout, env=self.env)

    def create_linux(self, name, disk_gb):
        self._change(name, ["create", "--linux", "--disk-size", str(disk_gb), name])

    def clone_image(self, reference, name, timeout):
        """A VM from a published image, which its reference pins by digest."""
        if "@sha256:" not in reference:
            raise TartError("refusing an image that is not pinned by digest")
        self._change(name, ["clone", reference, name], timeout=timeout)
        self._change(name, ["set", name, "--random-mac"])

    def clone(self, source, name):
        self._require(source)
        self._change(name, ["clone", source, name])
        # Two guests with one address would share a DHCP lease.
        self._change(name, ["set", name, "--random-mac"])

    def restore(self, name, source, cpus, memory_mib):
        """Replace a stopped VM with a fresh clone of `source`, keeping its
        network address and allocation. Not `clone --overwrite`: that moves the
        old VM to Tart's temporary directory without a lock, where any Tart
        command running at the same moment deletes it too, and the clone fails
        (seen with 2.43.0). Dying in between leaves a claimed worker without a
        VM, which a destroy releases."""
        self._require(source)
        mac = self.info(name)["mac"]
        self._change(name, ["delete", name])
        self._change(name, ["clone", source, name])
        self._change(name, ["set", name, "--mac", mac])
        self.allocate(name, cpus, memory_mib)

    def allocate(self, name, cpus, memory_mib):
        self._change(name, ["set", name, "--cpu", str(cpus), "--memory", str(memory_mib)])

    def _log(self, name):
        return self.home / "logs" / f"{name}.log"

    def vsock_path(self, name, port):
        """The host socket `start(vsock=port)` forwards to that guest port."""
        return self.home / "vms" / name / f"vsock-{port}.sock"

    def start(self, name, installer=None, vsock=None):
        """Start the VM and return once its display is up. `installer` is an
        ISO attached read-only; only then does the guest get USB, which
        carries the keyboard the bootstrap types on. `vsock` opens a guest
        port to the host over a socket beside the VM (`vsock_path`), and only
        then can the VM be suspended; starting a suspended VM restores it."""
        self._require(name)
        log = self._log(name)
        log.parent.mkdir(parents=True, exist_ok=True)
        extra = ["--disk", f"{installer}:ro"] if installer else ["--no-usb-accessories"]
        if vsock:
            extra += ["--vsock-socket", str(vsock), "--suspendable"]
        try:
            process = self.spawner([self.tool, "run", name, "--no-graphics", "--vnc-experimental", *ISOLATION, *extra],
                                   log, self.env)
        except OSError as err:
            raise StartRefused("vm_start_failed", f"{name} did not start: {err.strerror}") from err
        until = time.monotonic() + START_TIMEOUT_S
        while time.monotonic() < until:
            ended = process.poll() is not None
            text = log.read_text(errors="replace")
            if ended:
                if GUEST_LIMIT in text:
                    raise StartRefused("macos_guest_limit", f"{name} did not start: the host already runs the two "
                                       "macOS guests Apple allows; stop one of them")
                lines = text.strip().splitlines()
                raise StartRefused("vm_start_failed", f"{name} did not start: {lines[-1] if lines else 'no output'}")
            if rfb.endpoint(text):
                return
            self.sleep(0.2)
        self.stop(name)
        raise StartRefused("vm_start_failed", f"{name} did not start within {START_TIMEOUT_S}s")

    def stop(self, name):
        """End the VM at once, as if its power were cut. A clean shutdown is
        asked for inside the guest."""
        try:
            self._change(name, ["stop", name, "--timeout", str(STOP_GRACE_S)])
        except TartError as err:
            if NOT_RUNNING not in str(err):  # one that ended by itself is as good as stopped
                raise

    def suspend(self, name):
        self._change(name, ["suspend", name])

    def delete(self, name):
        self._change(name, ["delete", name])
        self._log(name).unlink(missing_ok=True)

    # The display

    def _display(self, name):
        self._require(name)
        log = self._log(name)
        endpoint = rfb.endpoint(log.read_text(errors="replace")) if log.is_file() else None
        if endpoint is None:
            raise TartError(f"{name} has no display server")
        return self.display(*endpoint)

    def capture(self, name, path):
        """The display as a PNG, whether or not the guest answers commands."""
        try:
            with self._display(name) as display:
                display.frame().save(path, "PNG")
        except (rfb.RfbError, OSError) as err:
            raise TartError(f"capturing the display of {name} failed: {err}") from err

    def type_text(self, name, text):
        try:
            with self._display(name) as display:
                display.type_text(text)
        except (rfb.RfbError, OSError) as err:
            raise TartError(f"typing on {name} failed: {err}") from err

from pathlib import Path
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import registry
import tart

VERSION = json.loads((Path(__file__).resolve().parents[3] / "infra/vm/tart.json").read_text())["version"]


class FakeTart:
    """Tart argv and the small part of TART_HOME the controller reads."""

    def __init__(self, state, reg=None):
        self.home = state / "tart"
        self.calls, self.tools, self.vms = [], [], {}
        self.version = VERSION
        self.serial = 0
        self.start_error = None
        self.ip_failures = 0
        self.display = mock.MagicMock()
        self.display.return_value.__enter__.return_value.frame.return_value = Image.new("RGB", (800, 600), "blue")
        self.adapter = tart.Tart("tart", self.home, self, reg, self.spawn, self.display, lambda seconds: None)

    def path(self, name):
        return self.home / "vms" / name

    def add(self, name, disk=16, state="stopped", source=None):
        path = self.path(name)
        path.mkdir(parents=True, exist_ok=True)
        self.serial += 1
        vm = self.vms[name] = dict(self.vms[source]) if source else {
            "Disk": disk, "MACAddress": f"02:00:00:00:00:{self.serial:02x}"}
        vm["state"] = state
        (path / "config.json").write_text(json.dumps(vm))
        (path / "nvram.bin").write_bytes(b"firmware")
        image = path / "disk.img"
        image.unlink(missing_ok=True)
        image.write_bytes((self.path(source) / "disk.img").read_bytes() if source else b"baseline")

    def record(self, argv, env):
        assert env["TART_HOME"] == str(self.home) and env["TART_NO_AUTO_PRUNE"] == "1"
        self.tools.append(argv[0])
        self.calls.append(argv[1:])

    def __call__(self, argv, timeout, env):
        self.record(argv, env)
        args = argv[1:]
        if args == ["--version"]:
            return self.version + "\n"
        if args == ["list", "--source", "local", "--format", "json"]:
            return json.dumps([{"Name": n, "State": v["state"]} for n, v in self.vms.items()])
        command, name, *rest = args
        vm = self.vms.get(name)
        if args[:3] == ["create", "--linux", "--disk-size"]:
            self.add(args[4], int(args[3]))
        elif command == "clone":
            source, target = args[1:]
            assert target not in self.vms
            self.add(target, source=None if "@sha256:" in source else source)
        elif vm is None:
            raise tart.TartError(f"{name} could not be found")
        elif command == "get" and rest == ["--format", "json"]:
            return json.dumps({"State": vm["state"], "Disk": vm["Disk"], "MACAddress": vm["MACAddress"]})
        elif command == "set":
            if rest == ["--random-mac"]:
                vm["MACAddress"] = f"02:00:00:00:01:{self.serial:02x}"
            elif rest[0] == "--mac":
                vm["MACAddress"] = rest[1]
            else:
                assert rest[::2] == ["--cpu", "--memory"]
                vm["CPU"], vm["Memory"] = map(int, rest[1::2])
            (self.path(name) / "config.json").write_text(json.dumps(vm))
        elif command == "stop" and rest[0] == "--timeout":
            if vm["state"] != "running":  # as Tart 2.43.0 answers
                raise tart.TartError(f'tart stop exited 2: VM "{name}" is not running')
            vm["state"] = "stopped"
        elif command == "suspend" and rest == []:
            vm["state"] = "suspended"
        elif command == "delete":
            shutil.rmtree(self.path(name))
            del self.vms[name]
        elif command == "ip" and rest[0] == "--wait":
            if self.ip_failures:
                self.ip_failures -= 1
                raise tart.TartError("no lease")
            return "192.0.2.30\n"
        else:
            raise AssertionError(argv)
        return ""

    def spawn(self, argv, log, env):
        self.record(argv, env)
        assert argv[1] == "run"
        name = argv[2]
        log.write_text(self.start_error or "vnc://:test@127.0.0.1:5900")
        if not self.start_error:
            self.vms[name]["state"] = "running"
            disk = self.path(name) / "disk.img"
            stamp = disk.stat().st_mtime_ns + 1_000_000_000
            os.utime(disk, ns=(stamp, stamp))
        return mock.Mock(poll=lambda: 1 if self.start_error else None)

    def mutations(self, name):
        return [c for c in self.calls if c[0] not in ("list", "get", "ip", "--version")
                and (c[-1] if c[0] in ("clone", "create") else c[1]) == name]


class TartTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = Path(tmp.name)
        reg = registry.Registry(state)
        self.fake = FakeTart(state, reg)
        self.tart = self.fake.adapter
        self.vm, self.base = "busybee-lab-worker", "busybee-lab-base"
        for name in (self.vm, self.base):
            reg.claim(name, "candidate", "linux", "run", None)
            self.fake.add(name)

    def test_start_names_guest_limit_and_early_exit(self):
        for error, code, message in (("exceeds the system limit", "macos_guest_limit", "Apple"),
                                     ("boot failed", "vm_start_failed", "boot failed")):
            self.fake.start_error = error
            with self.assertRaisesRegex(tart.StartRefused, message) as caught:
                self.tart.start(self.vm)
            self.assertEqual(caught.exception.code, code)

    def test_start_isolated_with_usb_only_for_installer(self):
        for installer, extra in ((None, ["--no-usb-accessories"]), ("boot.iso", ["--disk", "boot.iso:ro"])):
            self.tart.start(self.vm, installer)
            self.assertEqual(self.fake.calls[-1], ["run", self.vm, "--no-graphics", "--vnc-experimental",
                                                   "--no-audio", "--no-clipboard", *extra])
            self.tart.stop(self.vm)

    def test_only_a_vm_with_a_vsock_port_can_be_suspended(self):
        self.tart.start(self.vm, vsock=4000)
        self.assertEqual(self.fake.calls[-1][-4:], ["--no-usb-accessories", "--vsock-socket", "4000", "--suspendable"])
        self.tart.suspend(self.vm)
        self.assertEqual(self.tart.info(self.vm)["state"], "suspended")

    def test_stopping_a_vm_that_already_ended_succeeds(self):
        self.tart.stop(self.vm)
        self.assertEqual(self.tart.info(self.vm)["state"], "stopped")

    def test_all_changes_require_ownership(self):
        other = "busybee-lab-unclaimed"
        self.fake.add(other)
        for method, args in (
            ("create_linux", (other, 16)), ("clone_image", ("image@sha256:" + "a" * 64, other, 30)),
            ("clone", (other, self.vm)), ("clone", (self.vm, other)),
            ("restore", (other, self.vm, 2, 4096)), ("restore", (self.vm, other, 2, 4096)),
            ("allocate", (other, 2, 4096)), ("start", (other,)), ("stop", (other,)), ("suspend", (other,)), ("delete", (other,)),
            ("capture", (other, self.fake.home / "screen.png")), ("type_text", (other, "x")),
        ):
            with self.subTest(method=method, args=args), self.assertRaisesRegex(tart.TartError, "does not own"):
                getattr(self.tart, method)(*args)
        self.assertTrue(all(tart.is_read_only(c) for c in self.fake.calls))

    def test_clone_image_requires_digest(self):
        with self.assertRaisesRegex(tart.TartError, "digest"):
            self.tart.clone_image("image:latest", self.vm, 30)
        self.assertEqual(self.fake.calls, [])

    def test_restore_never_overwrites_a_vm_in_place(self):
        # Tart 2.43.0 fails such a clone when another command runs beside it.
        self.tart.restore(self.vm, self.base, 2, 4096)
        self.assertEqual([c[0] for c in self.fake.mutations(self.vm)], ["delete", "clone", "set", "set"])

    def test_restore_keeps_mac_and_reapplies_allocation(self):
        mac = self.tart.info(self.vm)["mac"]
        self.tart.restore(self.vm, self.base, 2, 4096)
        self.assertEqual(self.tart.info(self.vm)["mac"], mac)
        vm = self.fake.vms[self.vm]
        self.assertEqual((vm["CPU"], vm["Memory"]), (2, 4096))

    def test_display_log_is_private(self):
        log = self.fake.home / "display.log"
        with mock.patch.object(tart.subprocess, "Popen"):
            tart.spawn(["tart", "run", self.vm], log, self.tart.env)
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)

    def test_address_retries_until_deadline(self):
        with mock.patch.object(tart.time, "monotonic", side_effect=[0, 1, 2]):
            with self.assertRaisesRegex(tart.TartError, "deadline"):
                self.fake.ip_failures = 3
                self.tart.address(self.vm, 2)
        self.assertEqual([c[-1] for c in self.fake.calls], ["2", "1", "0"])
        self.fake.ip_failures = 1
        with mock.patch.object(tart.time, "monotonic", side_effect=[0, 1]):
            self.assertEqual(self.tart.address(self.vm, 30), "192.0.2.30")


if __name__ == "__main__":
    unittest.main()

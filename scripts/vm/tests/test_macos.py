"""macOS baselines and the leased macOS guest, against fake Tart and guests.

See docs/design/agent-lab.md §Build and validate templates and §macOS workers.
"""
from pathlib import Path
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import contracts
import guest
import lease
import macos
from test_tart import FakeTart, VERSION
import registry
import scenario
import supervisor
import tart
import template
import terminal_ops
import worker
from test_worker import FakeGuest

REPO = Path(__file__).resolve().parents[3]
CONFIG = {"state_dir": "build/vm",
          "deadlines": {"command": 60, "scenario": 120, "run": 600, "cleanup": 30},
          "budget": {"cpus": 4, "memory_mib": 8192, "storage_gib": 64},
          "worker": {"cpus": 4, "memory_mib": 8192, "storage_gib": 32, "artifact_mib": 64},
          "templates": {"macos": {"manifest": "templates/macos/manifest.json"}}}


class MacGuest:
    """A macOS guest answering the controller's commands. `missing` names the
    prerequisites it lacks; `marker_survives` breaks clone restoration."""

    def __init__(self, fake, access_key, missing=()):
        self.fake, self.access_key, self.missing = fake, access_key, set(missing)
        self.commands, self.users, self.files = [], [], {}
        self.marker_survives = False
        self.vm = None  # the VM this guest answers for, so a shutdown stops it
        self.nix_after = 0  # how many readiness probes see no /nix yet, as right after boot

    def run(self, command, timeout, stdin=None, tty=False, check=True, raw=False):
        self.commands.append((command, stdin))
        status, out = 0, ""
        if command == macos.MacLab.HOST_DEVICES:
            out = "shared-directory" if "isolation" in self.missing else ""
        elif "mount" in command and "/nix" in command:
            self.nix_after -= 1
            status = 1 if "nix" in self.missing or self.nix_after >= 0 else 0
        elif command.startswith("xcode-select -p"):
            status, out = (2, "") if "clt" in self.missing else (0, "/Library/Developer/CommandLineTools\n")
        elif command.startswith("timeout --version"):
            status, out = (127, "") if "timeout" in self.missing else (0, "timeout (GNU coreutils) 9.7\n")
        elif command.startswith("tty"):
            out = "/dev/ttys001\n40 120\n"
        elif command.startswith("cat > roundtrip"):
            self.files["roundtrip"] = stdin
        elif command.startswith("cat roundtrip"):
            out = self.files.pop("roundtrip")
        elif command.startswith("test -e reset-marker"):
            status = 0 if self.marker_survives else 1
        elif command.startswith("bash -s") and stdin and b"pgrep" in stdin:
            out = f"key: {self.access()}\n"
        elif command.startswith("sudo -n shutdown"):
            self.fake.vms[self.vm]["state"] = "stopped"
        elif command.startswith("sw_vers"):
            out = "26.6.2\n"
        elif command.startswith("uname -m"):
            out = "arm64\n"
        elif command.startswith("uname -r"):
            out = "25.6.0\n"
        elif "command -v timeout" in command:
            out = "/nix/store/0000-coreutils-9.7/bin/timeout\n"
        elif "--version" in command:
            out = "tool 1.0\n"
        if check and status != 0:
            raise guest.GuestError(f"`{command}` exited {status}")
        if raw:
            return status, out if isinstance(out, bytes) else out.encode(), ""
        return status, out.decode() if isinstance(out, bytes) else out, ""

    def access(self):
        return Path(self.access_key()).read_text().strip()

    def wait(self, deadline):
        pass


class Lab:
    """A temporary repository with the macOS infra, a registry and a fake host."""

    def __init__(self, test, config=CONFIG):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        git = ["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        shutil.copytree(REPO / template.INFRA / "macos", self.repo / template.INFRA / "macos")
        shutil.copy(REPO / "flake.lock", self.repo / "flake.lock")
        shutil.copytree(REPO / "tests" / "scenarios", self.repo / "tests" / "scenarios",
                        ignore=shutil.ignore_patterns("__pycache__", "tests"))
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-qm", "one"], check=True)
        subprocess.run([*git, "tag", "-a", "0.1.0", "-m", "0.1.0"], check=True)
        self.config = config
        self.state = contracts.state_dir(config, self.repo)
        self.reg = registry.Registry(self.state)
        self.fake = FakeTart(self.state, self.reg)
        self.tart = self.fake.adapter
        self.authorize = mock.Mock()
        self.pin_path = self.repo / macos.INFRA / "baseline.json"
        self.pin = json.loads(self.pin_path.read_text())
        self.pin.update(user="fixture", password="fixture")
        self.pin_path.write_text(json.dumps(self.pin))
        port = mock.patch.object(guest, "wait_for_port")
        port.start()
        test.addCleanup(port.stop)
        run = subprocess.run

        def local(argv, **kwargs):
            if argv[0] == "ssh-keygen":
                key = Path(argv[-1])
                key.write_text("fixture")
                key.with_suffix(".pub").write_text("fixture-public")
                return
            return run(argv, **kwargs)

        commands = mock.patch.object(subprocess, "run", local)
        commands.start()
        test.addCleanup(commands.stop)
        self.guests = []
        self.connected = []
        self.missing = ()
        self.ways = []

    def connect(self, ip, key, known_hosts, accept_new=False, user="root", posix=False):
        g = MacGuest(self.fake, lambda: self.candidate_key(), self.missing)
        g.vm = next(n for n, vm in self.fake.vms.items() if vm["state"] == "running")
        self.connected.append(g)
        self.guests.append({"key": Path(key).name, "user": user, "posix": posix, "accept_new": accept_new})
        return g

    def candidate_key(self):
        return next(self.state.glob("templates/macos/candidates/*/access.pub"))

    def mac(self):
        lab = macos.MacLab(self.repo, self.config, self.tart, self.reg, connect=self.connect)
        lab.authorize = self.authorize
        lab.open_logins = lambda g, timeout: self.ways
        lab.sleep = lambda seconds: None
        return lab

    def built(self):
        result = self.mac().build("macos", "arm64")
        assert result["status"] == "success", result
        return result["data"]["candidate"]


def codes(result):
    return {f["code"] for f in result["findings"]}


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.lab = Lab(self)

    def test_candidate_uses_the_pinned_image_and_its_own_access(self):
        run_id = self.lab.built()
        vm = f"busybee-lab-tpl-macos-{run_id}"
        clone = next(c for c in self.lab.fake.calls if c[0] == "clone")
        pin = self.lab.pin
        self.assertEqual(clone, ["clone", pin["image"], vm])
        self.assertRegex(clone[1], r"@sha256:[0-9a-f]{64}$")
        self.assertEqual(self.lab.reg.get(vm)["role"], "candidate")
        self.assertEqual(self.lab.fake.mutations(pin["image"]), [])
        changes = self.lab.fake.mutations(vm)
        self.assertEqual([c[0] for c in changes], ["clone", "set", "set", "run"])
        for flag in ("--no-audio", "--no-clipboard", "--no-usb-accessories"):
            self.assertIn(flag, changes[-1])
        self.assertIn(("sudo -n shutdown -h now", None), self.lab.connected[-1].commands)
        cdir = template.candidate_dir(self.lab.state, "macos", run_id)
        self.lab.authorize.assert_called_once_with("192.0.2.30", pin["user"], pin["password"], "fixture-public",
                                                   cdir / "image_known_hosts", mock.ANY)
        self.assertEqual([(g["key"], g["accept_new"]) for g in self.lab.guests], [("access", False)] * 2)
        self.assertTrue(all(g["user"] == pin["user"] and g["posix"] for g in self.lab.guests))
        record = json.loads((cdir / "candidate.json").read_text())
        self.assertEqual((record["status"], record["guest_user"]), ("built", pin["user"]))
        manifest = record["manifest"]
        self.assertEqual((manifest["os"], manifest["arch"]), ("macos", "arm64"))
        self.assertEqual((manifest["image"], manifest["image_id"]), (vm, self.lab.tart.fingerprint(vm)))
        self.assertEqual(manifest["lock_hashes"]["image"], pin["image"].split("@")[1])
        self.assertIn("command_line_tools", manifest["tools"])
        self.assertIn("infra/vm/macos/provision.sh", manifest["lock_hashes"])

    def test_the_dependency_cache_is_warmed_and_timeout_installed(self):
        self.lab.built()
        ran = "\n".join(c for g in self.lab.connected for c, _ in g.commands)
        self.assertIn("nix develop -c cargo fetch", ran)
        # GNU timeout bounds every exec; it comes from the dev shell's own coreutils.
        self.assertIn("nix profile add /nix/store/0000-coreutils-9.7", ran)
        provisioned = self.lab.connected[0].commands
        self.assertTrue(any(b"softwareupdate" in (stdin or b"") for _, stdin in provisioned))

    def test_build_requires_access_to_the_image(self):
        self.lab.authorize.side_effect = guest.GuestError("image login refused")
        result = self.lab.mac().build("macos", "arm64")
        self.assertEqual(result["status"], "environment_failure")
        self.assertIn("image login refused", result["findings"][0]["message"])
        self.assertEqual(self.lab.reg.entries(), {})
        self.assertEqual(self.lab.fake.vms, {})

    def test_an_unpinned_source_is_not_cloned(self):
        self.lab.pin_path.write_text(json.dumps({**self.lab.pin, "image": "image:latest"}))
        result = self.lab.mac().build("macos", "arm64")
        self.assertIn("digest", result["findings"][0]["message"])
        self.assertEqual(self.lab.fake.calls, [])
        self.assertEqual(self.lab.reg.entries(), {})

    def test_the_macos_guest_limit_is_a_named_finding(self):
        self.lab.fake.start_error = "exceeds the system limit"
        result = self.lab.mac().build("macos", "arm64")
        self.assertEqual(result["status"], "environment_failure")
        self.assertIn("macos_guest_limit", codes(result))
        # The failed candidate is cleaned up through ownership like any other.
        self.assertEqual(list(self.lab.fake.vms), [])
        self.assertEqual(self.lab.reg.entries(), {})


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.lab = Lab(self)
        self.run_id = self.lab.built()
        self.vm = f"busybee-lab-tpl-macos-{self.run_id}"
        self.lab.guests.clear()
        self.lab.fake.calls.clear()

    def validate(self):
        return self.lab.mac().validate("macos", self.run_id)

    def record(self):
        path = template.candidate_dir(self.lab.state, "macos", self.run_id) / "candidate.json"
        return json.loads(path.read_text())

    def test_macos_template_validates_unattended_capabilities(self):
        result = self.validate()
        self.assertEqual(result["status"], "success", result["findings"])
        checks = result["data"]["checks"]
        self.assertEqual(list(checks), list(macos.CAPABILITIES))
        self.assertEqual({c["status"] for c in checks.values()}, {"pass"})
        for needle in ("nix_store", "dev_tools", "terminal_transport", "console_capture", "clean_reset"):
            self.assertIn(needle, checks)
        self.assertEqual(checks["terminal_transport"]["tty"], "/dev/ttys001")
        manifest = self.record()["manifest"]
        self.assertTrue(manifest["validated_at"])
        self.assertEqual(self.lab.tart.fingerprint(self.vm), manifest["image_id"])
        clones = [c for c in self.lab.fake.calls if c[0] == "clone"]
        target = clones[0][-1]
        self.assertEqual(clones, [["clone", self.vm, target], ["clone", self.vm, target]])
        # Access is unattended: the run's key, pinned host key, no bootstrap key.
        self.assertEqual({(g["key"], g["accept_new"]) for g in self.lab.guests}, {("access", False)})
        self.assertEqual([n for n in self.lab.fake.vms if n.startswith("busybee-lab-val-")], [])

    def test_the_nix_store_is_awaited_after_boot(self):
        # determinate-nixd mounts /nix some seconds after SSH answers.
        original = self.lab.connect

        def slow(*args, **kwargs):
            g = original(*args, **kwargs)
            g.nix_after = 3
            return g
        self.lab.connect = slow
        lab = self.lab.mac()
        lab.sleep = lambda seconds: None
        result = lab.validate("macos", self.run_id)
        self.assertEqual(result["status"], "success", result["findings"])

    def test_a_missing_prerequisite_is_named_before_eligibility(self):
        for missing, needle in ((("clt",), "Command Line Tools"), (("nix",), "/nix"), (("timeout",), "timeout")):
            with self.subTest(missing):
                self.lab.missing = missing
                # A store that never mounts is waited for until the command deadline.
                self.lab.config = {**CONFIG, "deadlines": {**CONFIG["deadlines"], "command": 1}}
                result = self.validate()
                self.assertEqual(result["status"], "environment_failure")
                text = "\n".join(f["message"] for f in result["findings"])
                self.assertIn(needle, text)
                self.assertEqual(self.record()["status"], "rejected")
                self.assertIsNone(self.record()["manifest"]["validated_at"])

    def test_a_clone_with_host_devices_is_disposed(self):
        self.lab.missing = ("isolation",)
        result = self.validate()
        self.assertEqual(result["status"], "environment_failure")
        check = result["data"]["checks"]["host_isolation"]
        self.assertEqual(check["status"], "fail")
        self.assertIn("shared-directory", check["reason"])
        self.assertEqual(list(self.lab.fake.vms), [self.vm])
        self.assertEqual(list(self.lab.reg.entries()), [self.vm])

    def test_a_clone_that_still_takes_the_published_password_is_rejected(self):
        self.lab.ways = ["ssh password"]
        result = self.validate()
        self.assertEqual(result["status"], "environment_failure")
        self.assertIn("closed_logins: fail: the guest can be entered without its key: ssh password",
                      [f["message"] for f in result["findings"]])

    def test_every_way_in_beside_the_key_is_named(self):
        g = mock.Mock(ip="192.0.2.30", user="fixture", known_hosts="known")
        for offered, port_open, expected in (("publickey", False, []), ("publickey,password", False, ["ssh password"]),
                                             ("publickey", True, ["screen sharing"])):
            refusal = subprocess.CompletedProcess([], 255, "", f"fixture@192.0.2.30: Permission denied ({offered}).")
            with self.subTest(offered=offered, port_open=port_open), \
                    mock.patch.object(macos.subprocess, "run", return_value=refusal), \
                    mock.patch.object(macos.socket, "create_connection", side_effect=None if port_open else OSError):
                self.assertEqual(macos.open_logins(g, 5), expected)
                # A shared connection of the user's configuration would answer instead of the guest.
                self.assertEqual(macos.subprocess.run.call_args.args[0][:3], ["ssh", "-F", "/dev/null"])
        # No answer is not a closed door.
        silent = subprocess.CompletedProcess([], 255, "", "Connection refused")
        with mock.patch.object(macos.subprocess, "run", return_value=silent), self.assertRaises(RuntimeError):
            macos.open_logins(g, 5)

    def test_a_nix_store_whose_daemon_does_not_answer_is_not_ready(self):
        # A guest can mount /nix and run nix seconds before the daemon accepts a connection.
        with tempfile.TemporaryDirectory() as tmp:
            stubs = {"mount": "echo '/dev/disk3s7 on /nix (apfs, local)'",
                     "nix": f'case "$1" in --version) echo nix ;; *) test -e {tmp}/daemon ;; esac'}
            for name, body in stubs.items():
                Path(tmp, name).write_text(f"#!/bin/sh\n{body}\n")
                Path(tmp, name).chmod(0o755)
            env = {**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"}
            def ready():
                return subprocess.run(["sh", "-c", macos.NIX_READY], env=env, capture_output=True).returncode == 0
            self.assertFalse(ready())
            Path(tmp, "daemon").touch()
            self.assertTrue(ready())

    def test_the_image_login_ignores_the_user_s_ssh_configuration(self):
        done = subprocess.CompletedProcess([], 0, b"", b"")
        with mock.patch.object(macos.subprocess, "run", return_value=done) as run:
            macos.authorize("192.0.2.30", "fixture", "fixture", "fixture-public", self.lab.state / "known_hosts", 5)
        self.assertEqual(run.call_args.args[0][:3], ["ssh", "-F", "/dev/null"])

    def test_a_reset_that_keeps_a_marker_is_rejected(self):
        original = self.lab.connect

        def leaky(*args, **kwargs):
            g = original(*args, **kwargs)
            g.marker_survives = True
            return g
        self.lab.connect = leaky
        result = self.validate()
        self.assertIn("clean_reset", "\n".join(f["message"] for f in result["findings"]))


CANDIDATE = "r-20261003T000000Z-abcdef"
BASELINE_VM = f"busybee-lab-tpl-macos-{CANDIDATE}"


class Leases:
    """A promoted macOS baseline, and in-process supervisors that hold a run's
    lease the way the real one does: through a duplicate of the creator's
    descriptor, closed when the supervisor dies."""

    def __init__(self, test):
        self.lab = Lab(test)
        self.lab.fake.add(BASELINE_VM, disk=128)
        self.reg, self.state = self.lab.reg, self.lab.state
        self.reg.claim(BASELINE_VM, "candidate", "macos", CANDIDATE, "2026-10-03T00:00:00Z")
        self.promote(CANDIDATE, BASELINE_VM)
        self.revision = subprocess.run(["git", "-C", str(self.lab.repo), "rev-parse", "HEAD"], capture_output=True,
                                       text=True, check=True).stdout.strip()
        self.guest = FakeGuest()
        self.now = 1_000_000.0
        self.held = {}  # run id -> the descriptor its supervisor holds
        self.leased = {}  # run id -> the lock that says its supervisor has the lease
        self.supervisors = {}
        test.addCleanup(lambda: [os.close(fd) for fd in self.held.values()])

    def promote(self, candidate, image):
        cdir = template.candidate_dir(self.state, "macos", candidate)
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "candidate.json").write_text(json.dumps({"run_id": candidate, "guest_user": "operator7"}))
        template._write_json(template.manifest_path(self.state, "macos"), {
            "schema": contracts.TEMPLATE_SCHEMA, "name": "macos", "candidate": candidate, "os": "macos",
            "arch": "arm64", "image": image, "image_id": self.lab.tart.fingerprint(image),
            "provisioning_revision": "0" * 40,
            "lock_hashes": {}, "tools": {}, "tart_version": VERSION,
            "validated_at": "2026-10-03T00:00:00Z"})

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def supervise(self, run_id, lease=None):
        if lease is not None:
            self.held[run_id] = os.dup(lease.fileno())
            self.leased[run_id] = open(worker.lease_lock(self.state, run_id), "a")
            fcntl.flock(self.leased[run_id], fcntl.LOCK_EX | fcntl.LOCK_NB)
        if run_id not in self.supervisors:
            self.supervisors[run_id] = supervisor.Supervisor(self.workers(), run_id,
                                                             alive=lambda pid: pid in self.guest.live)
        if run_id in self.held and not self.supervisors[run_id].tick():
            self.kill_supervisor(run_id)  # nothing left to watch: the process ends, and its lease with it

    def settle(self):
        """Time passes: every live supervisor ticks once."""
        for run_id in list(self.held):
            self.supervise(run_id)

    def kill_supervisor(self, run_id):
        os.close(self.held.pop(run_id))
        self.leased.pop(run_id).close()

    def connect(self, record, deadline):
        self.guest.vm = self.lab.fake.vms[record["worker"]]
        return self.guest

    def workers(self):
        return worker.Workers(self.lab.repo, CONFIG, self.lab.tart, self.reg, lambda path: 500,
                              connect=self.connect, supervise=self.supervise,
                              clock=self.clock, sleep=self.sleep, slot_wait_s=5)

    def create(self):
        self.settle()
        result = self.workers().create("macos", self.revision)
        assert result["status"] == "success", result
        return result["data"]["run_id"]

    def slot(self):
        return [n for n, e in self.reg.entries().items() if e["role"] == "worker" and e["template"] == "macos"]


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.l = Leases(self)
        self.fake = self.l.lab.fake

    def record(self, run_id):
        return json.loads((worker.run_dir(self.l.state, run_id) / "worker.json").read_text())

    def test_a_macos_worker_leases_the_slot_for_its_own_clone(self):
        first = self.l.create()
        [slot] = self.l.slot()
        self.assertEqual(slot, contracts.worker_name(first))
        entry = self.l.reg.get(slot)
        self.assertEqual((entry["run_id"], entry["parent"]), (first, BASELINE_VM))
        record = self.record(first)
        self.assertEqual(contracts.worker_errors(record), [])
        self.assertEqual((record["worker"], record["image"]), (slot, BASELINE_VM))
        self.assertEqual(record["image_id"], self.l.lab.tart.fingerprint(BASELINE_VM))
        self.assertEqual(self.l.workers().destroy(first)["status"], "success")
        self.assertNotIn(slot, self.fake.vms)
        self.assertIsNone(self.l.reg.get(slot))
        self.assertEqual(self.record(first)["status"], "destroyed")
        second = self.l.create()
        self.assertNotEqual(first, second)
        self.assertEqual(self.l.slot(), [contracts.worker_name(second)])
        clones = [c for c in self.fake.calls if c[0] == "clone"]
        self.assertEqual(clones, [["clone", BASELINE_VM, contracts.worker_name(r)] for r in (first, second)])

    def test_macos_reserves_storage_for_linux_admission(self):
        self.l.create()
        workers = self.l.workers()
        workers.free_gib = lambda path: 63
        self.assertIn("storage_exhausted", codes(workers._admit("worker create", "linux")))

    def test_every_grant_restores_the_slot_before_the_guest_is_used(self):
        for _ in range(2):
            before = len(self.fake.calls)
            run_id = self.l.create()
            record = self.record(run_id)
            changes = self.fake.mutations(record["worker"])
            self.assertEqual(changes[0], ["clone", record["image"], record["worker"]])
            self.assertIn(changes[0], self.fake.calls[before:])
            self.assertEqual(changes[-1][0], "run")
            self.assertEqual(self.l.workers().destroy(run_id)["status"], "success")

    def test_the_slot_is_not_counted_against_the_linux_workers(self):
        # Two Linux workers (claimed, as by creations in flight) fill the Linux
        # cap; the macOS slot has its own lease and is still granted.
        for _ in range(2):
            run_id = contracts.new_run_id()
            worker.run_dir(self.l.state, run_id).mkdir(parents=True)
            self.l.reg.claim(contracts.worker_name(run_id), "worker", "linux", run_id, "2026-10-01T00:00:00Z",
                             parent=BASELINE_VM)
        run_id = self.l.create()
        self.assertEqual(self.l.reg.get(self.l.slot()[0])["run_id"], run_id)

    def test_a_second_lease_waits_in_line(self):
        first = self.l.create()
        result = self.l.workers().create("macos", self.l.revision)
        self.assertEqual(result["status"], "environment_failure")
        self.assertIn("lease_wait_timeout", codes(result))
        self.assertEqual(self.l.reg.get(self.l.slot()[0])["run_id"], first)

    def test_a_holder_that_died_frees_the_slot_and_the_next_grant_resets(self):
        dead = self.l.create()
        self.l.kill_supervisor(dead)  # SIGKILL: its descriptor closes, its record still says ready
        before = len(self.fake.calls)
        after = self.l.create()
        self.assertEqual(self.record(dead)["status"], "failed")
        self.assertIn("lease_lost", [e["event"] for e in self.l.workers().events(dead)])
        self.assertEqual(self.l.reg.get(self.l.slot()[0])["run_id"], after)
        calls = self.fake.calls[before:]
        self.assertLess(calls.index(["delete", contracts.worker_name(dead)]),
                        calls.index(["clone", BASELINE_VM, contracts.worker_name(after)]))
        self.assertNotIn(contracts.worker_name(dead), self.fake.vms)
        # The dead holder can no longer reach the guest, and destroying it changes nothing of the new lease.
        with self.assertRaises(worker.Refused):
            self.l.workers().exec(dead, ["true"], "/", {}, 10)
        self.assertEqual(self.l.workers().destroy(dead)["status"], "success")
        self.assertEqual(self.l.reg.get(self.l.slot()[0])["run_id"], after)

    def operation_vm(self, name, role="validation", status=None, killed=True):
        """The guest of a probe, validation or template build, whose controller
        was killed unless told otherwise."""
        run_id = contracts.new_run_id()
        vm = f"{registry.PREFIX}{'tpl' if role == 'candidate' else 'val'}-{name}-{run_id}"
        if status:
            cdir = template.candidate_dir(self.l.state, name, run_id)
            cdir.mkdir(parents=True)
            template._write_json(cdir / "candidate.json", {"run_id": run_id, "vm": vm, "status": status})
        self.l.reg.claim(vm, role, name, run_id, "2026-10-01T00:00:00Z")
        self.fake.add(vm, state="running")
        if killed:
            os.close(self.l.reg.live.pop(vm))  # what the kernel does when the process ends
        return vm

    def test_a_clone_a_killed_probe_left_is_removed_before_the_next_grant(self):
        vm = self.operation_vm("macos")
        self.l.create()
        self.assertNotIn(vm, self.fake.vms)
        self.assertIsNone(self.l.reg.get(vm))

    def test_a_guest_a_killed_build_left_is_removed_before_the_next_grant(self):
        vm = self.operation_vm("macos", role="candidate", status="building")
        self.l.create()
        self.assertNotIn(vm, self.fake.vms)
        self.assertIsNone(self.l.reg.get(vm))
        [record] = [json.loads(p.read_text()) for p in self.l.state.glob("templates/macos/**/candidate.json")
                    if vm in p.read_text()]
        self.assertEqual(record["status"], "failed")

    def test_built_candidates_are_never_taken_for_abandoned(self):
        for status in ("built", "validated", "rejected"):
            vm = self.operation_vm("macos", role="candidate", status=status)
            self.l.workers().status()
            self.assertIsNone(self.l.workers()._slot_blocked())
            self.assertIn(vm, self.fake.vms, status)

    def test_a_clone_whose_console_cannot_be_saved_still_frees_the_slot(self):
        vm = self.operation_vm("macos")
        with mock.patch.object(self.l.lab.tart, "capture", side_effect=tart.TartError("no display")):
            self.assertIsNone(self.l.workers()._slot_blocked())
        self.assertNotIn(vm, self.fake.vms)

    def test_status_removes_what_a_killed_operation_left_and_nothing_in_use(self):
        self.l.now = 2_000_000_000.0  # past every deadline: a host that slept is no reason to delete
        gone, live = self.operation_vm("linux"), self.operation_vm("linux", killed=False)
        status = self.l.workers().status()
        self.assertIn("abandoned_vm", codes(status))
        self.assertNotIn(gone, self.fake.vms)
        self.assertIn(live, self.fake.vms)
        self.assertIn(BASELINE_VM, self.fake.vms)

    def test_a_dead_holder_s_guest_is_left_to_the_operation_using_it(self):
        dead = self.l.create()
        self.l.kill_supervisor(dead)
        with worker.locked(self.l.workers()._lock(dead)):
            result = self.l.workers().create("macos", self.l.revision)
        self.assertIn("lease_wait_timeout", codes(result))
        self.assertIn("in use", result["findings"][0]["message"])
        self.assertIn(contracts.worker_name(dead), self.fake.vms)

    def test_evidence_kept_just_before_the_slot_is_checked_stays(self):
        run_id = self.l.create()
        self.l.kill_supervisor(run_id)
        workers, real = self.l.workers(), worker.locked

        def retained_first(path, wait=True):
            if path == workers._lock(run_id):  # a collection that ended just now
                record = self.record(run_id)
                worker.template._write_json(worker.run_dir(self.l.state, run_id) / "worker.json",
                                            {**record, "status": "retained"})
            return real(path, wait)
        with mock.patch.object(worker, "locked", retained_first):
            self.assertIn("uncollected evidence", workers._slot_blocked())
        self.assertIn(contracts.worker_name(run_id), self.fake.vms)

    def test_a_reset_of_a_retained_worker_takes_the_lease_back(self):
        run_id = self.l.create()
        self.l.guest.fail_on = "diff --cached"
        self.assertEqual(self.l.workers().destroy(run_id)["status"], "incomplete_collection")
        self.l.settle()
        self.assertNotIn(run_id, self.l.held)  # halted, with nothing left to watch
        self.l.guest.fail_on = None
        self.l.supervisors.clear()
        self.assertEqual(self.l.workers().reset(run_id)["status"], "success")
        self.assertIn(run_id, self.l.held)
        self.assertIn("lease_wait_timeout", codes(self.l.workers().create("macos", self.l.revision)))
        self.assertEqual(self.record(run_id)["status"], "ready")

    def test_a_reset_after_the_supervisor_died_takes_the_lease_back(self):
        run_id = self.l.create()
        self.l.kill_supervisor(run_id)
        self.l.supervisors.clear()
        self.assertEqual(self.l.workers().reset(run_id)["status"], "success")
        self.assertIn(run_id, self.l.held)

    def test_a_reset_is_not_fooled_by_a_supervisor_without_the_lease(self):
        # `vmctl status` started one meanwhile; it gives way as soon as it looks.
        run_id = self.l.create()
        self.l.kill_supervisor(run_id)
        self.l.supervisors.clear()
        with worker.locked(worker.run_dir(self.l.state, run_id) / "supervisor.lock"):
            self.assertEqual(self.l.workers().reset(run_id)["status"], "success")
        self.assertIn(run_id, self.l.held)

    def test_a_reset_reads_the_worker_once_it_has_its_lock(self):
        run_id = self.l.create()
        workers, real = self.l.workers(), worker.locked

        def destroyed_first(path, wait=True):
            if path == workers._lock(run_id):
                with mock.patch.object(worker, "locked", real):
                    self.assertEqual(self.l.workers().destroy(run_id)["status"], "success")
            return real(path, wait)
        with mock.patch.object(worker, "locked", destroyed_first), self.assertRaises(worker.Refused) as refused:
            workers.reset(run_id)
        self.assertEqual(refused.exception.code, "target_not_owned")
        self.assertNotIn(contracts.worker_name(run_id), self.fake.vms)

    def test_a_reset_gives_up_when_the_slot_stays_taken(self):
        run_id = self.l.create()
        self.l.kill_supervisor(run_id)
        self.l.supervisors.clear()
        other = self.l.workers().slot.try_hold()
        self.addCleanup(other.close)
        result = self.l.workers().reset(run_id)
        self.assertEqual(codes(result), {"reset_incomplete"})
        self.assertIn("slot", result["findings"][0]["message"])
        self.assertNotEqual(self.record(run_id)["status"], "ready")

    def serve(self, run_id, lease_fd=None):
        """What each tick of a real supervisor process's loop saw: whether the
        run's lease lock was held."""
        seen = []

        def tick(watch):
            seen.append(worker.held(worker.lease_lock(self.l.state, run_id)))
            return False
        with mock.patch.object(supervisor.Supervisor, "tick", tick), mock.patch.object(supervisor.time, "sleep"):
            supervisor.serve(self.l.workers(), run_id, lease_fd)
        return seen

    def test_a_supervisor_says_that_it_holds_the_lease(self):
        run_id = self.l.create()
        self.l.kill_supervisor(run_id)
        self.assertEqual(self.serve(run_id), [True])  # taken back
        held = self.l.workers().slot.try_hold()
        self.addCleanup(held.close)
        self.assertEqual(self.serve(run_id, held.fileno()), [True])  # inherited
        self.assertFalse(worker.held(worker.lease_lock(self.l.state, run_id)))
        with worker.locked(self.l.workers()._lock(run_id)):  # started without it during a reset
            self.assertEqual(self.serve(run_id), [])

    def test_a_restarted_supervisor_takes_its_lease_back_only_while_it_holds_it(self):
        run_id = self.l.create()
        self.l.kill_supervisor(run_id)
        held = self.l.workers().rehold(run_id)
        self.assertIsNotNone(held)
        self.assertEqual(self.record(run_id)["status"], "ready")
        held.close()
        # Someone else holds the slot's lock now: the run has lost its lease.
        other = self.l.workers().slot.try_hold()
        self.addCleanup(other.close)
        self.assertIsNone(self.l.workers().rehold(run_id))
        self.assertEqual(self.record(run_id)["status"], "failed")
        self.assertIn("lease_lost", [e["event"] for e in self.l.workers().events(run_id)])

    def test_a_supervisor_started_while_the_lease_is_being_created_leaves_it_alone(self):
        # `vmctl status` reconciles while `worker create macos` still holds the
        # run's operation lock and the slot: that is no lost lease.
        run_id = contracts.new_run_id()
        rdir = worker.run_dir(self.l.state, run_id)
        rdir.mkdir(parents=True)
        record = {"run_id": run_id, "template": "macos", "status": "provisioning"}
        template._write_json(rdir / "worker.json", record)
        creating = self.l.workers().slot.try_hold()
        self.addCleanup(creating.close)
        with worker.locked(self.l.workers()._lock(run_id)):
            self.assertIsNone(self.l.workers().rehold(run_id))
        self.assertEqual(self.record(run_id)["status"], "provisioning")
        self.assertNotIn("lease_lost", [e["event"] for e in self.l.workers().events(run_id)])

    def test_the_supervisor_inherits_the_lease_descriptor(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_id = "r-20261003T000000Z-000000"
            rdir = worker.run_dir(tmp, run_id)
            rdir.mkdir(parents=True)
            slot = lease.Slot(tmp)
            held = slot.try_hold()
            # Stands in for `vmctl supervise`: it takes the run's supervisor lock
            # and checks that the descriptor it was given is the held lease.
            script = ("import fcntl, sys, time; s = open(sys.argv[1], 'a'); fcntl.flock(s, fcntl.LOCK_EX); "
                      "fd = int(sys.argv[sys.argv.index('--lease-fd') + 1]); fcntl.flock(fd, fcntl.LOCK_EX | "
                      "fcntl.LOCK_NB); time.sleep(30)")
            child = []
            real = supervisor.subprocess.Popen

            def popen(*args, **kwargs):
                child.append(real(*args, **kwargs))
                return child[-1]
            supervisor.subprocess.Popen = popen
            try:
                supervisor.ensure(tmp, run_id, [sys.executable, "-c", script, str(rdir / "supervisor.lock")],
                                  lease=held)
            finally:
                supervisor.subprocess.Popen = real
            self.addCleanup(lambda: (child[0].kill(), child[0].wait()))
            held.close()
            # The child holds it alone now: nobody else can take it until it ends.
            self.assertIsNone(slot.try_hold())
            self.assertIsNone(child[0].poll())
            child[0].kill()
            child[0].wait()
            again = slot.try_hold()
            self.assertIsNotNone(again)
            again.close()

    def test_a_retained_holder_keeps_the_slot_until_destroyed(self):
        kept = self.l.create()
        record = self.record(kept)
        record["status"] = "retained"
        template._write_json(worker.run_dir(self.l.state, kept) / "worker.json", record)
        self.l.kill_supervisor(kept)  # a frozen worker's supervisor has nothing left to watch
        self.l.settle()
        blocked = self.l.workers().create("macos", self.l.revision)
        self.assertIn("lease_wait_timeout", codes(blocked))
        self.assertIn(kept, "\n".join(f["message"] for f in blocked["findings"]))

    def test_a_slot_guest_that_cannot_be_prepared_is_removed(self):
        self.fake.start_error = "usb isolation failed"
        result = self.l.workers().create("macos", self.l.revision)
        self.assertEqual(result["status"], "environment_failure")
        self.assertIn("usb", result["findings"][0]["message"])
        self.assertEqual(self.l.slot(), [])
        self.assertEqual(list(self.fake.vms), [BASELINE_VM])

    def test_a_new_baseline_replaces_an_idle_slot(self):
        old = self.l.create()
        [slot] = self.l.slot()
        self.l.workers().destroy(old)
        candidate = contracts.new_run_id()
        new_vm = f"busybee-lab-tpl-macos-{candidate}"
        self.fake.add(new_vm)
        self.l.reg.claim(new_vm, "candidate", "macos", candidate, "2026-10-03T00:00:00Z")
        self.l.promote(candidate, new_vm)
        run_id = self.l.create()
        [replacement] = self.l.slot()
        self.assertNotEqual(replacement, slot)
        self.assertNotIn(slot, self.fake.vms)
        self.assertEqual(self.l.reg.get(replacement)["parent"], new_vm)
        self.assertEqual(self.record(run_id)["candidate"], candidate)


class MacWorkerTests(unittest.TestCase):
    def setUp(self):
        self.l = Leases(self)
        self.run_id = self.l.create()

    def test_scenarios_run_as_root_from_the_lab_accounts_checkout(self):
        scenario.run(self.l.workers(), self.run_id, "wedged-task", "prepared")
        command = json.loads(next(worker.run_dir(self.l.state, self.run_id).glob("exec/*/command.json")).read_text())
        self.assertEqual(command["cwd"], "/Users/operator7/busybee")
        # The exec user is the lab account; the runner must start as root to drop to nobody.
        self.assertEqual(command["argv"][:4], ["nix", "develop", "-c", "sudo"])
        self.assertIn("python3", command["argv"])

    def test_the_terminal_driver_is_linux_only(self):
        with self.assertRaises(worker.Refused) as caught:
            terminal_ops.open_terminal(self.l.workers(), self.run_id, ["true"], 80, 24, None, {}, 60)
        self.assertEqual(caught.exception.code, "platform_unsupported")

    def test_the_public_export_hides_the_guest_account(self):
        self.l.guest.stdout = b"  501 operator7 S 00:42 /usr/sbin/sshd: operator7@ttys000\n"
        self.l.workers().exec(self.run_id, ["ps", "-ax"], "/Users/operator7/busybee", {}, 30)
        self.l.workers().collect(self.run_id)
        out = self.l.state / self.l.workers().export(self.run_id)["data"]["path"]
        blob = b"".join(p.read_bytes() for p in sorted(out.rglob("*")) if p.is_file())
        self.assertNotIn(b"operator7", blob)
        self.assertIn(b"<guest-user>", blob)

    def test_observations_parse_bsd_elapsed_times(self):
        self.assertEqual(worker._seconds("2-03:04:05"), 2 * 86400 + 3 * 3600 + 4 * 60 + 5)
        self.assertEqual(worker._seconds("04:05"), 245)
        self.assertEqual(worker._seconds("42"), 42)


class QueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dead = set()
        self.slot = lease.Slot(tmp.name, alive=lambda pid: pid not in self.dead)

    def test_waiters_are_served_in_arrival_order(self):
        tickets = [self.slot.join(f"run-{n}") for n in range(3)]
        self.assertEqual([self.slot.ahead(t) for t in tickets], [0, 1, 2])
        self.slot.leave(tickets[0])
        self.assertEqual([self.slot.ahead(t) for t in tickets[1:]], [0, 1])

    def test_a_waiter_whose_process_is_gone_is_skipped(self):
        first = self.slot.join("run-a")
        second = self.slot.join("run-b")
        queue = json.loads((self.slot.dir / "queue.json").read_text())
        queue["waiting"][0]["pid"] = 999_999_999
        (self.slot.dir / "queue.json").write_text(json.dumps(queue))
        self.dead.add(999_999_999)
        self.assertEqual(self.slot.ahead(second), 0)

    def test_the_lock_is_exclusive_and_freed_with_its_holder(self):
        held = self.slot.try_hold()
        self.assertIsNotNone(held)
        self.assertIsNone(self.slot.try_hold())
        held.close()
        again = self.slot.try_hold()
        self.assertIsNotNone(again)
        again.close()

    def test_a_waiter_reports_its_position(self):
        held = self.slot.try_hold()
        self.addCleanup(held.close)
        now = [0.0]
        slot = lease.Slot(self.slot.dir.parent.parent, clock=lambda: now[0],
                          sleep=lambda s: now.__setitem__(0, now[0] + s))
        heard = []
        with self.assertRaises(lease.Waited):
            slot.acquire("run-b", 3, lambda ahead, why: heard.append((ahead, why)), lambda: None)
        self.assertEqual(heard, [(1, "a lease holds the slot")])
        self.assertEqual(json.loads((slot.dir / "queue.json").read_text())["waiting"], [])


if __name__ == "__main__":
    unittest.main()

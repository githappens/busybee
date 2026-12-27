"""The smoke commands' own logic, without a VM: see docs/design/agent-lab.md §Smoke checks."""
from pathlib import Path
import os
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import contracts
import registry
import smoke
import template
from test_tart import FakeTart

CONFIG = {"state_dir": "build/vm", "worker": {"cpus": 2, "memory_mib": 4096, "storage_gib": 16},
          "deadlines": {"command": 60, "scenario": 60, "run": 60, "cleanup": 60}}


class Service:
    """The guest service's side of the VM's socket."""

    def __init__(self, path, reply):
        self.path, self.reply, self.served = path, reply, 0
        self.listener = socket.socket(socket.AF_UNIX)
        here = os.open(".", os.O_RDONLY)  # bound by a relative name: the path is too long for an address
        try:
            os.chdir(path.parent)
            self.listener.bind(path.name)
        finally:
            os.fchdir(here)
            os.close(here)
        self.listener.listen()
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                peer, _ = self.listener.accept()
            except OSError:
                return
            with peer:
                self.served += 1
                peer.sendall(self.reply(peer.recv(400).decode().strip(), self.served).encode())


class AskTests(unittest.TestCase):
    def service(self, reply):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        deep = Path(tmp.name) / ("d" * 60) / ("e" * 60)
        deep.mkdir(parents=True)
        service = Service(deep / "vsock-4000.sock", reply)
        self.addCleanup(service.listener.close)
        return service.path

    def test_a_round_trip_through_a_path_longer_than_a_socket_address(self):
        path = self.service(lambda line, n: f"{line} pid=7 served={n} addresses=0\n")
        self.assertGreater(len(str(path)), 104)
        self.assertEqual(smoke.ask(path), (7, 1, 0))

    def test_an_answer_to_another_question_is_refused(self):
        path = self.service(lambda line, n: "stale pid=7 served=1 addresses=0\n")
        with self.assertRaisesRegex(OSError, "answered"):
            smoke.ask(path)

    def test_a_guest_that_keeps_its_addresses_never_counts_as_offline(self):
        path = self.service(lambda line, n: f"{line} pid=7 served={n} addresses=2\n")
        with mock.patch.object(smoke.time, "sleep"), self.assertRaisesRegex(smoke.SmokeFailed, "still has 2 IP"):
            smoke.ask_until(path, 0.2, lambda answer: answer[2] == 0)


class ProbeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.state = root / "build" / "vm"
        self.reg = registry.Registry(self.state)
        self.fake = FakeTart(self.state, self.reg)
        self.base = "busybee-lab-tpl-linux-x"
        self.reg.claim(self.base, "candidate", "linux", "x", None)
        self.fake.add(self.base)
        cdir = template.candidate_dir(self.state, "linux", "x")
        cdir.mkdir(parents=True)
        (cdir / "host.pub").write_text("ssh-ed25519 AAAA lab")
        self.manifest = {"candidate": "x", "image": self.base, "image_id": self.fake.adapter.fingerprint(self.base)}
        repo = Path(__file__).resolve().parents[3]
        self.guest = mock.Mock()
        self.lab = template.Lab(repo, CONFIG, self.fake.adapter, self.reg, connect=lambda *a, **k: self.guest,
                                root=root)

    def probe(self, answers):
        with mock.patch.object(smoke, "ask", side_effect=answers), mock.patch.object(smoke.time, "sleep"):
            return smoke.vsock(self.lab, "linux", self.manifest)

    def assertCleaned(self):
        self.assertEqual(set(self.fake.vms), {self.base})
        self.assertEqual(set(self.reg.entries()), {self.base})

    def test_the_same_service_answers_after_the_restore(self):
        result = self.probe([(7, 1, 2), (7, 2, 1), (7, 3, 0), OSError("restoring"), (7, 4, 0)])
        self.assertEqual(result["status"], "success", result["findings"])
        self.assertEqual({c["status"] for c in result["data"]["checks"].values()}, {"pass"})
        self.assertIn("suspend", [c[0] for c in self.fake.calls])
        self.assertCleaned()

    def test_a_guest_that_booted_again_is_not_a_restore(self):
        result = self.probe([(7, 1, 2), (7, 2, 0), (9, 1, 0)])
        self.assertEqual(result["status"], "environment_failure")
        self.assertIn("booted again", result["data"]["checks"]["restore"]["reason"])
        self.assertCleaned()

    def test_a_modified_baseline_is_not_probed(self):
        self.manifest["image_id"] = "sha256:other"
        result = self.probe([])
        self.assertEqual([f["code"] for f in result["findings"]], ["baseline_modified"])
        self.assertCleaned()


class TwoGuestTests(unittest.TestCase):
    """The order of events and the cleanup; real guests are covered by `vmctl smoke`."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workers = mock.Mock(state=Path(tmp.name), config=CONFIG)
        self.made, self.destroyed, self.cut, self.execs, self.marks = [], [], [], {}, {}
        self.held_result = "timeout"
        self.leak = False
        w = self.workers
        w.create.side_effect = self.create
        w.destroy.side_effect = self.destroy
        w.exec.side_effect = self.exec
        w.wait.side_effect = self.wait
        w.reset.side_effect = lambda run: self.marks.pop(run) and self.ok({})
        w._owned.side_effect = lambda run: (f"vm-{run}", {})
        w.tart.stop.side_effect = self.cut.append

    @staticmethod
    def ok(data):
        return contracts.result("x", "success", "done", data=data)

    def create(self, name, revision):
        run = f"r{len(self.made)}"
        self.made.append(run)
        if self.leak and run == "r2":
            self.marks[run] = "guest-a"
        return self.ok({"run_id": run})

    def destroy(self, run):
        self.destroyed.append(run)
        self.marks.pop(run, None)
        return self.ok({})

    def out(self, text):
        path = self.workers.state / "stdout"
        path.write_text(text + "\n")
        return self.ok({"stdout": "stdout", "elapsed_s": 1.0, "exec": "0001"})

    def exec(self, run, argv, cwd, env, timeout, detach=False):
        if argv[0] == "cat":
            return self.out(self.marks[run]) if run in self.marks else \
                contracts.result("exec", "product_failure", "exited 1", data={"stdout": "stdout"})
        if "MARK" in env:
            self.marks[run] = env["MARK"]
        return self.out("")

    def wait(self, run, handle):
        if f"vm-{run}" in self.cut:
            return contracts.result("exec", self.held_result, "the guest stopped answering")
        return self.out(self.marks.get(run, "built"))

    def run_smoke(self):
        with mock.patch.object(smoke.time, "sleep"):
            return smoke.two_guests(self.workers, "a" * 40)

    def test_one_guest_is_cut_off_and_replaced(self):
        result = self.run_smoke()
        self.assertEqual(result["status"], "success", result["findings"])
        self.assertEqual(self.cut, ["vm-r0"])
        self.assertEqual(sorted(self.destroyed), sorted(self.made))

    def test_an_interrupted_command_must_not_report_success(self):
        self.held_result = "success"
        result = self.run_smoke()
        self.assertEqual(result["status"], "environment_failure")
        self.assertIn("reported success", result["findings"][0]["message"])
        self.assertEqual(sorted(self.destroyed), sorted(self.made))

    def test_state_that_reaches_the_replacement_fails(self):
        self.leak = True
        result = self.run_smoke()
        self.assertIn("reached its replacement", result["findings"][0]["message"])
        self.assertEqual(sorted(self.destroyed), sorted(self.made))


class MarkTests(unittest.TestCase):
    """`marked` tells a file that is absent from a guest that did not answer."""

    def marked(self, status):
        workers = mock.Mock(state=Path("/"))
        workers.exec.return_value = {"status": status, "summary": status, "findings": [], "data": {}}
        return smoke.marked(workers, "r-1")

    def test_only_a_failed_read_means_the_file_is_absent(self):
        self.assertIsNone(self.marked("product_failure"))
        for status in ("timeout", "environment_failure"):
            with self.subTest(status), self.assertRaisesRegex(smoke.SmokeFailed, "could not be read"):
                self.marked(status)


if __name__ == "__main__":
    unittest.main()

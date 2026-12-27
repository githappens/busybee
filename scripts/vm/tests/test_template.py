from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import contracts
import tart
from test_tart import FakeTart, VERSION
import registry
import template


class State:
    def __init__(self, test):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.state = State(self).root
        self.fake = FakeTart(self.state, registry.Registry(self.state))
        self.tart = self.fake.adapter

    def test_mutations_refuse_a_vm_the_controller_does_not_own(self):
        for call in (lambda: self.tart.start("unrelated-vm"), lambda: self.tart.delete("busybee-lab-x"),
                     lambda: self.tart.stop("someone-else"),
                     lambda: self.tart.create_linux("busybee-lab-unclaimed", template.DISK_GB)):
            with self.assertRaises(tart.TartError):
                call()
        self.assertEqual(self.fake.calls, [])

    def test_a_claim_must_carry_the_lab_prefix(self):
        reg = registry.Registry(self.state)
        with self.assertRaises(ValueError):
            reg.claim("unrelated-vm", "candidate", "linux", contracts.new_run_id(), "2026-10-01T00:00:00Z")

    def test_claimed_vms_can_be_operated(self):
        reg = registry.Registry(self.state)
        reg.claim("busybee-lab-tpl-linux-x", "candidate", "linux", contracts.new_run_id(), "2026-10-01T00:00:00Z")
        self.tart.create_linux("busybee-lab-tpl-linux-x", template.DISK_GB)
        self.tart.start("busybee-lab-tpl-linux-x")
        self.assertEqual([c[0] for c in self.fake.calls], ["create", "run"])

    def test_an_installed_candidate_loses_its_host_devices(self):
        reg = registry.Registry(self.state)
        reg.claim("busybee-lab-tpl-linux-x", "candidate", "linux", contracts.new_run_id(), "2026-10-01T00:00:00Z")
        vm = "busybee-lab-tpl-linux-x"
        self.tart.create_linux(vm, template.DISK_GB)
        self.tart.start(vm, "installer.iso")
        self.tart.stop(vm)
        self.tart.start(vm)
        self.assertEqual(self.fake.calls[-1], ["run", vm, "--no-graphics", "--vnc-experimental",
                                               "--no-audio", "--no-clipboard", "--no-usb-accessories"])

    def test_a_candidate_gets_an_explicitly_sized_disk(self):
        reg = registry.Registry(self.state)
        reg.claim("busybee-lab-tpl-linux-x", "candidate", "linux", contracts.new_run_id(), "2026-10-01T00:00:00Z")
        self.tart.create_linux("busybee-lab-tpl-linux-x", template.DISK_GB)
        self.assertEqual(self.fake.calls, [["create", "--linux", "--disk-size", "16", "busybee-lab-tpl-linux-x"]])

    def test_the_registry_survives_a_new_controller(self):
        run_id = contracts.new_run_id()
        registry.Registry(self.state).claim("busybee-lab-a", "candidate", "linux", run_id, "2026-10-01T00:00:00Z")
        again = registry.Registry(self.state)
        self.assertEqual(again.get("busybee-lab-a")["run_id"], run_id)
        with self.assertRaises(ValueError):
            again.claim("busybee-lab-a", "candidate", "linux", run_id, "2026-10-01T00:00:00Z")
        again.release("busybee-lab-a")
        self.assertIsNone(registry.Registry(self.state).get("busybee-lab-a"))

    def test_racing_controllers_lose_no_claim(self):
        script = ("import sys; sys.path.insert(0, sys.argv[1]); import registry; r = registry.Registry(sys.argv[2])\n"
                  "for i in range(40): r.claim(f'busybee-lab-{sys.argv[3]}-{i}', 'worker', 'linux', 'r', None)")
        here = str(Path(registry.__file__).parent)
        racing = [subprocess.Popen([sys.executable, "-c", script, here, str(self.state), n]) for n in "abc"]
        self.assertEqual([p.wait() for p in racing], [0, 0, 0])
        self.assertEqual(len(registry.Registry(self.state).entries()), 120)

    def test_an_operation_s_vm_is_in_use_until_its_controller_ends(self):
        script = ("import sys, time; sys.path.insert(0, sys.argv[1]); import registry\n"
                  "registry.Registry(sys.argv[2]).claim('busybee-lab-a', 'validation', 'linux', 'r', None)\n"
                  "r = registry.Registry(sys.argv[2]); r.claim('busybee-lab-b', 'candidate', 'linux', 'r', None)\n"
                  "print('claimed', flush=True); time.sleep(60)")
        child = subprocess.Popen([sys.executable, "-c", script, str(Path(registry.__file__).parent), str(self.state)],
                                 stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.stdout.close)
        self.assertEqual(child.stdout.readline(), "claimed\n")
        reg = registry.Registry(self.state)
        self.assertTrue(reg.in_use("busybee-lab-b"))
        child.kill()
        child.wait()
        self.assertFalse(reg.in_use("busybee-lab-b"))


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.state = State(self).root
        self.reg = registry.Registry(self.state)
        self.vm = "busybee-lab-tpl-linux-x"
        self.reg.claim(self.vm, "candidate", "linux", contracts.new_run_id(), "2026-10-01T00:00:00Z")
        self.fake = FakeTart(self.state, self.reg)
        self.fake.add(self.vm)
        self.lab = template.Lab(self.state, {"state_dir": "build/vm"}, self.fake.adapter, self.reg)

    def test_a_vm_is_deleted_before_its_claim_is_released(self):
        self.assertEqual(self.lab._dispose(self.vm, self.state / "console.png"), [])
        self.assertEqual(self.fake.mutations(self.vm), [["delete", self.vm]])
        self.assertIsNone(self.reg.get(self.vm))

    def test_an_unanswered_delete_keeps_the_claim(self):
        with mock.patch.object(self.lab.tart, "delete", side_effect=tart.TartError("delete failed")):
            notes = self.lab._dispose(self.vm, self.state / "console.png")
        self.assertTrue(notes)
        self.assertIsNotNone(self.reg.get(self.vm))

    def test_linux_shutdown_runs_inside_the_guest(self):
        self.lab.config["deadlines"] = {"command": 10, "run": 60}
        self.lab._start()
        self.lab.tart.start(self.vm)
        guest = mock.Mock()

        def shutdown(command, timeout, check):
            self.assertEqual(command, "systemctl poweroff")
            self.assertFalse(check)
            self.fake.vms[self.vm]["state"] = "stopped"

        guest.run.side_effect = shutdown
        self.lab._halt(self.vm, guest)
        guest.run.assert_called_once()
        self.assertEqual([c[0] for c in self.fake.mutations(self.vm)], ["run"])

    def test_a_claim_without_a_vm_can_be_released(self):
        self.lab.tart.delete(self.vm)
        self.assertEqual(self.lab._dispose(self.vm, self.state / "console.png"), [])
        self.assertFalse(self.reg.owns(self.vm))


CLEAN = {"processes": [], "sockets": [], "paths": [], "authorized_keys": ["ssh-ed25519 AAAA bootstrap"]}


class TaskStateTests(unittest.TestCase):
    def test_baseline_has_no_task_state(self):
        bootstrap = "ssh-ed25519 AAAA bootstrap"
        self.assertEqual(template.task_state_problems(CLEAN, bootstrap), [])
        dirty = {"processes": ["pueued", "bzbd"], "sockets": ["/run/user/0/bzbd.sock"],
                 "paths": ["/root/.local/share/pueue", "/root/.local/state/busybee/leases.json"],
                 "authorized_keys": [bootstrap, "ssh-ed25519 BBBB run-credential"]}
        problems = template.task_state_problems(dirty, bootstrap)
        text = "\n".join(problems)
        for needle in ("pueued", "bzbd", "bzbd.sock", "pueue", "leases.json", "run-credential"):
            self.assertIn(needle, text)


def candidate(state, run_id, status="built"):
    record = {"run_id": run_id, "status": status, "vm": f"busybee-lab-tpl-linux-{run_id}",
              "manifest": {"schema": contracts.TEMPLATE_SCHEMA, "name": "linux", "candidate": run_id, "os": "linux",
                           "arch": "aarch64", "image": f"busybee-lab-tpl-linux-{run_id}",
                           "image_id": "sha256:" + "0" * 64,
                           "provisioning_revision": "0" * 40, "lock_hashes": {}, "tools": {},
                           "tart_version": VERSION,
                           "validated_at": "2026-10-01T00:00:00Z"}}
    path = template.candidate_dir(state, "linux", run_id) / "candidate.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(record))
    return record


class PromotionTests(unittest.TestCase):
    def setUp(self):
        self.state = State(self).root

    def test_failed_template_is_not_promoted(self):
        good, bad = contracts.new_run_id(), contracts.new_run_id()
        candidate(self.state, good, "validated")
        self.assertEqual(template.promote(self.state, "linux", good)["status"], "success")
        before = template.manifest_path(self.state, "linux").read_text()

        candidate(self.state, bad, "rejected")
        result = template.promote(self.state, "linux", bad)
        self.assertEqual(result["status"], "environment_failure")
        self.assertIn("candidate_not_validated", {f["code"] for f in result["findings"]})
        self.assertEqual(template.manifest_path(self.state, "linux").read_text(), before)

    def test_promotion_retains_the_previous_baseline(self):
        first, second = contracts.new_run_id(), contracts.new_run_id()
        candidate(self.state, first, "validated")
        candidate(self.state, second, "validated")
        template.promote(self.state, "linux", first)
        template.promote(self.state, "linux", second)
        manifest = json.loads(template.manifest_path(self.state, "linux").read_text())
        self.assertEqual(manifest["candidate"], second)
        retained = json.loads((self.state / "templates" / "linux" / "retained.json").read_text())
        self.assertEqual([m["candidate"] for m in retained], [first])
        self.assertEqual(contracts.manifest_errors(manifest), [])


class EligibilityTests(unittest.TestCase):
    def test_a_failed_or_unsupported_capability_prevents_eligibility(self):
        checks = {name: {"status": "pass"} for name in template.CAPABILITIES}
        self.assertEqual(template.ineligibility(checks), [])
        checks["console_capture"] = {"status": "unsupported", "reason": "capture returned no image"}
        checks["clean_reset"] = {"status": "fail", "reason": "marker survived the reset"}
        del checks["file_roundtrip"]
        reasons = "\n".join(template.ineligibility(checks))
        for needle in ("console_capture", "capture returned no image", "clean_reset", "file_roundtrip"):
            self.assertIn(needle, reasons)


if __name__ == "__main__":
    unittest.main()

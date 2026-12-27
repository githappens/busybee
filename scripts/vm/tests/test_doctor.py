from pathlib import Path
import argparse
import json
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import contracts
import lease
import tart
from test_tart import FakeTart, VERSION
import vmctl

VALID_CONFIG = """\
schema = 2
state_dir = "build/vm"

[deadlines]
command = 600
scenario = 1800
run = 7200
cleanup = 300

[budget]
cpus = 4
memory_mib = 8192
storage_gib = 64

[worker]
cpus = 2
memory_mib = 4096
storage_gib = 32
artifact_mib = 1024

[templates.linux]
manifest = "templates/linux/manifest.json"
"""


def manifest(**overrides):
    value = {
        "schema": contracts.TEMPLATE_SCHEMA, "name": "linux", "candidate": "r-20261001T000000Z-abcdef",
        "os": "linux", "arch": "arm64",
        "image": "busybee-lab-baseline", "image_id": "sha256:" + "a" * 64,
        "provisioning_revision": "0123456789abcdef0123456789abcdef01234567",
        "lock_hashes": {"infra/vm/flake.lock": "sha256:00"}, "tools": {"nix": "2.30"},
        "tart_version": VERSION,
        "validated_at": "2026-10-01T00:00:00Z",
    }
    value.update(overrides)
    return value


class FakeHost:
    def __init__(self, tools=("tart",)):
        self.tools = set(tools)

    def which(self, name):
        raise AssertionError("doctor must not search PATH")

    def executable(self, path):
        return Path(path).name in self.tools

    def cpus(self):
        return 12

    def memory_mib(self):
        return 32768

    def free_storage_gib(self, path):
        return 500

    def os_name(self):
        return "Darwin"

    def arch(self):
        return "arm64"


class Repo:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.fake = FakeTart(self.root / "build/vm")
        (self.root / "build" / "vm").mkdir(parents=True)

    def write_config(self, text=VALID_CONFIG):
        path = self.root / "build" / "vm" / "local.toml"
        path.write_text(text)
        return path

    def write_manifest(self, value):
        path = self.root / "build" / "vm" / "templates" / "linux" / "manifest.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))

    def tree(self):
        return {str(p.relative_to(self.root)): (p.stat().st_mtime_ns if p.is_file() else None)
                for p in sorted(self.root.rglob("*"))}

    def doctor(self, runner=None, host=None, config=None):
        return vmctl.doctor(self.root, config or self.root / "build" / "vm" / "local.toml",
                            host or FakeHost(), runner or self.fake)


def codes(result, severity="error"):
    return {f["code"] for f in result["findings"] if f["severity"] == severity}


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.repo = Repo()
        self.addCleanup(self.repo.tmp.cleanup)

    def test_doctor_reports_missing_prerequisites(self):
        # Missing tools.
        self.repo.write_config()
        result = self.repo.doctor(host=FakeHost(tools=()))
        self.assertEqual(result["status"], "environment_failure")
        self.assertIn("tool_missing", codes(result))

        # Invalid config.
        self.repo.write_config("schema = 2\nstate_dir = 3\n")
        result = self.repo.doctor()
        self.assertEqual(result["status"], "environment_failure")
        self.assertIn("config_invalid", codes(result))

        # Missing config file is its own finding, not an invalid one.
        result = self.repo.doctor(config=self.repo.root / "build" / "vm" / "absent.toml")
        self.assertIn("config_missing", codes(result))

        # Missing baseline: tools and config are fine, no template yet.
        self.repo.write_config()
        result = self.repo.doctor()
        self.assertEqual(codes(result), {"baseline_missing"})
        self.assertEqual(result["status"], "environment_failure")

        def unavailable(argv, timeout, env):
            raise tart.TartError("unavailable")

        self.assertIn("tart_unavailable", codes(self.repo.doctor(runner=unavailable)))

    def ready(self):
        self.repo.write_config()
        vm = manifest()["image"]
        self.repo.fake.add(vm)
        self.repo.write_manifest(manifest(image_id=self.repo.fake.adapter.fingerprint(vm)))
        return self.repo.fake.path(vm)

    def test_a_ready_host_and_baseline_pass(self):
        self.ready()
        result = self.repo.doctor()
        self.assertEqual(result["status"], "success", result["findings"])
        self.assertEqual(result["schema"], contracts.RESULT_SCHEMA)
        self.assertEqual(result["data"]["tart"]["version"], VERSION)
        self.assertEqual(result["data"]["templates"]["linux"]["state"], "ready")
        self.assertEqual(set(self.repo.fake.tools), {str(self.repo.root / vmctl.TART_APP)})

    def test_a_baseline_whose_disk_is_gone_is_missing(self):
        (self.ready() / "disk.img").unlink()
        self.assertIn("baseline_missing", codes(self.repo.doctor()))

    def test_a_modified_baseline_is_ineligible(self):
        (self.ready() / "nvram.bin").write_bytes(b"changed")
        result = self.repo.doctor()
        self.assertEqual(codes(result), {"baseline_modified"})
        self.assertEqual(result["data"]["templates"]["linux"]["state"], "ineligible")

    def test_unpinned_version_is_refused(self):
        self.ready()
        self.repo.fake.version = "0.0.1"
        result = self.repo.doctor()
        self.assertEqual(result["status"], "environment_failure")
        self.assertEqual(codes(result), {"tool_version"})

    def test_unsupported_host_is_refused(self):
        self.ready()
        host = FakeHost()
        host.arch = lambda: "x86_64"
        self.assertEqual(codes(self.repo.doctor(host=host)), {"host_unsupported"})

    def test_missing_home_is_left_absent(self):
        self.repo.write_config()
        self.repo.write_manifest(manifest())
        before = self.repo.tree()
        self.assertEqual(codes(self.repo.doctor()), {"baseline_missing"})
        self.assertEqual(self.repo.tree(), before)
        self.assertEqual(self.repo.fake.calls, [["--version"]])

    def test_a_budget_larger_than_the_host_fails(self):
        self.repo.write_config(VALID_CONFIG.replace("cpus = 4", "cpus = 64"))
        self.assertIn("budget_exceeds_host", codes(self.repo.doctor()))

    def test_doctor_reports_the_linux_worker_cap(self):
        self.repo.write_config()
        result = self.repo.doctor()
        self.assertEqual(result["data"]["config"]["concurrency"], {"linux_workers": 2})
        self.repo.write_config(VALID_CONFIG + "\n[concurrency]\nlinux_workers = 3\n")
        result = self.repo.doctor()
        self.assertEqual(result["data"]["config"]["concurrency"], {"linux_workers": 3})
        # [budget] bounds one worker; the peak is every Linux worker at once.
        self.assertEqual(result["data"]["config"]["peak"], {"cpus": 6, "memory_mib": 12288, "storage_gib": 96})
        self.assertNotIn("concurrency_exceeds_host", codes(result))
        self.assertIn("workers: up to 3 Linux at once, each within the per-worker budget of 4 cpus, 8192 MiB, "
                      "64 GiB; together 6 cpus, 12288 MiB, 96 GiB", vmctl.summary(result))

    def test_more_concurrent_workers_than_the_host_holds_is_a_warning(self):
        # 2 cpus per worker, 12 on the host: seven Linux workers need 14.
        self.repo.write_config(VALID_CONFIG + "\n[concurrency]\nlinux_workers = 7\n")
        result = self.repo.doctor()
        found = [f for f in result["findings"] if f["code"] == "concurrency_exceeds_host"]
        self.assertEqual([f["severity"] for f in found], ["warning"])
        self.assertIn("cpus", found[0]["message"])
        self.assertIn("7 Linux worker(s)", found[0]["message"])

    def test_the_macos_slot_counts_toward_the_peak(self):
        self.repo.write_config(VALID_CONFIG + '\n[templates.macos]\nmanifest = "templates/macos/manifest.json"\n')
        peak = self.repo.doctor()["data"]["config"]["peak"]
        self.assertEqual(peak, {"cpus": 6, "memory_mib": 12288, "storage_gib": 96})

    def test_doctor_is_read_only(self):
        self.ready()
        before = self.repo.tree()
        self.repo.doctor()
        self.assertEqual(self.repo.tree(), before)
        self.assertTrue(self.repo.fake.calls)
        for args in self.repo.fake.calls:
            self.assertTrue(tart.is_read_only(args), args)

    def test_the_adapter_refuses_anything_but_a_query(self):
        for args in (["run", "x"], ["clone", "x", "y"], ["delete", "x"], ["stop", "x"],
                     ["set", "x", "--random-mac"], ["list", "--source", "local", "--format", "json", "--extra"]):
            self.assertFalse(tart.is_read_only(args))
            with self.assertRaises(tart.TartError):
                self.repo.fake.adapter.query(args)
        self.assertEqual(self.repo.fake.calls, [])

    def test_human_and_json_output_carry_no_private_values(self):
        self.ready()
        path = self.repo.root / "private/bin/tart"
        self.repo.write_config(VALID_CONFIG + f'\n[tart]\npath = "{path}"\n')
        result = self.repo.doctor()
        self.assertEqual(set(self.repo.fake.tools), {str(path)})
        for text in (json.dumps(result), vmctl.summary(result)):
            for private in (str(self.repo.root), manifest()["image"], manifest()["candidate"],
                            self.repo.fake.adapter.fingerprint(manifest()["image"])):
                self.assertNotIn(private, text)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.repo = Repo()
        self.addCleanup(self.repo.tmp.cleanup)

    def errors(self, text):
        return contracts.config_errors(tomllib.loads(text), self.repo.root)

    def test_the_example_config_is_valid(self):
        example = Path(__file__).resolve().parents[3] / "infra" / "vm" / "local.example.toml"
        self.assertEqual(self.errors(example.read_text()), [])

    def test_local_config_rejects_invalid_budgets(self):
        cases = {
            "zero deadline": VALID_CONFIG.replace("command = 600", "command = 0"),
            "negative deadline": VALID_CONFIG.replace("run = 7200", "run = -1"),
            "unbounded deadline": VALID_CONFIG.replace("run = 7200", "run = 10000000"),
            "float deadline": VALID_CONFIG.replace("command = 600", "command = 600.5"),
            "infinite deadline": VALID_CONFIG.replace("run = 7200", "run = inf"),
            "command outlives scenario": VALID_CONFIG.replace("command = 600", "command = 3600"),
            "scenario outlives run": VALID_CONFIG.replace("scenario = 1800", "scenario = 9000"),
            "missing deadline": VALID_CONFIG.replace("cleanup = 300\n", ""),
            "zero cpus": VALID_CONFIG.replace("cpus = 4", "cpus = 0"),
            "absurd memory": VALID_CONFIG.replace("memory_mib = 8192", "memory_mib = 99999999999"),
            "tiny storage": VALID_CONFIG.replace("storage_gib = 64", "storage_gib = 1"),
            "string budget": VALID_CONFIG.replace("cpus = 4", 'cpus = "4"'),
            "boolean budget": VALID_CONFIG.replace("cpus = 4", "cpus = true"),
            "unknown key": VALID_CONFIG.replace("[budget]", "[budget]\ngpus = 1"),
            "worker over budget": VALID_CONFIG.replace("memory_mib = 4096", "memory_mib = 16384"),
            "missing worker allocation": VALID_CONFIG.replace("[worker]\ncpus = 2\nmemory_mib = 4096\n"
                                                              "storage_gib = 32\nartifact_mib = 1024\n", ""),
            "missing artifact budget": VALID_CONFIG.replace("artifact_mib = 1024\n", ""),
            "tiny artifact budget": VALID_CONFIG.replace("artifact_mib = 1024", "artifact_mib = 1"),
            "no linux workers": VALID_CONFIG + "\n[concurrency]\nlinux_workers = 0\n",
            "unbounded linux workers": VALID_CONFIG + "\n[concurrency]\nlinux_workers = 100\n",
            "unknown concurrency key": VALID_CONFIG + "\n[concurrency]\nlinux_workers = 2\nmacos_workers = 2\n",
            "wrong schema": VALID_CONFIG.replace("schema = 2", "schema = 1"),
            "state outside build/vm": VALID_CONFIG.replace('"build/vm"', '"build/other"'),
            "absolute state": VALID_CONFIG.replace('"build/vm"', '"/tmp/vm"'),
            "escaping state": VALID_CONFIG.replace('"build/vm"', '"build/vm/../../src"'),
            "escaping manifest": VALID_CONFIG.replace('"templates/linux/manifest.json"', '"../../../etc/x.json"'),
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.assertTrue(self.errors(text), f"{name} was accepted")

    def test_a_symlinked_state_dir_cannot_escape(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        (self.repo.root / "build" / "vm").rmdir()
        (self.repo.root / "build" / "vm").symlink_to(outside.name)
        self.assertTrue(self.errors(VALID_CONFIG))

    def test_a_nested_state_dir_is_allowed(self):
        self.assertEqual(self.errors(VALID_CONFIG.replace('"build/vm"', '"build/vm/state"')), [])

    def test_templates_only_accept_a_manifest(self):
        mac = VALID_CONFIG + '\n[templates.macos]\nmanifest = "templates/macos/manifest.json"\n'
        self.assertEqual(self.errors(mac), [])
        for text in (VALID_CONFIG, mac):
            for key in ("clone_strategy", "source", "user", "bootstrap_key"):
                self.assertTrue(self.errors(text + f'{key} = "obsolete"\n'))

    def test_tart_requires_an_absolute_path(self):
        self.assertTrue(self.errors(VALID_CONFIG + '\n[tart]\npath = "bin/tart"\n'))


class ManifestTests(unittest.TestCase):
    def test_manifest_schema(self):
        self.assertEqual(contracts.manifest_errors(manifest()), [])
        for broken in (manifest(schema="other"), manifest(os="windows"), manifest(image=""),
                       manifest(image_id="latest"), {k: v for k, v in manifest().items() if k != "image_id"},
                       manifest(extra=1), manifest(os="macos", clone_modes=["full"])):
            self.assertTrue(contracts.manifest_errors(broken), broken)
        self.assertEqual(contracts.manifest_errors(manifest(os="macos")), [])


class ContractTests(unittest.TestCase):
    def test_run_and_worker_ids(self):
        run_id = contracts.new_run_id()
        self.assertTrue(contracts.valid_run_id(run_id), run_id)
        self.assertEqual(contracts.worker_name(run_id), f"busybee-lab-{run_id}")
        for bad in ("", "r-1", "../x", "r-20261001T000000Z-xyz123"):
            self.assertFalse(contracts.valid_run_id(bad), bad)

    def test_worker_ownership_record(self):
        run_id = contracts.new_run_id()
        record = {"schema": contracts.WORKER_SCHEMA, "run_id": run_id, "worker": contracts.worker_name(run_id),
                  "image": manifest()["image"], "image_id": manifest()["image_id"], "template": "linux",
                  "candidate": manifest()["candidate"], "status": "ready",
                  "allocation": {"cpus": 2, "memory_mib": 4096, "storage_gib": 32, "artifact_mib": 1024},
                  "source": {"revision": "0" * 40, "patch_sha256": None},
                  "created_at": "2026-10-01T00:00:00Z", "deadline": "2026-10-01T02:00:00Z"}
        self.assertEqual(contracts.worker_errors(record), [])
        self.assertTrue(contracts.worker_errors({**record, "worker": "someone-elses-vm"}))
        self.assertTrue(contracts.worker_errors({**record, "deadline": "2026-09-30T00:00:00Z"}))
        self.assertTrue(contracts.worker_errors({**record, "image_id": "latest"}))
        self.assertTrue(contracts.worker_errors({**record, "source": {"revision": "main"}}))
        leased = {**record, "template": "macos"}
        self.assertEqual(contracts.worker_errors(leased), [])
        self.assertTrue(contracts.worker_errors({**leased, "worker": "someone-elses-mac"}))

    def test_result_states_are_the_documented_set(self):
        self.assertEqual(set(contracts.RESULT_STATES), {
            "success", "product_failure", "environment_failure", "timeout", "cancelled",
            "incomplete_collection", "unsupported"})


class CliTests(unittest.TestCase):
    SCRIPT = Path(__file__).resolve().parents[1] / "vmctl.py"

    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(self.SCRIPT), *args], capture_output=True, text=True)

    def test_terminal_operations_are_implemented(self):
        # They parse and reach the controller: without a config they fail as an
        # environment failure, never as an unimplemented operation.
        run = "r-20261001T000000Z-abcdef"
        with tempfile.TemporaryDirectory() as tmp:
            config = ["--config", str(Path(tmp) / "absent.toml")]
            for argv in (["terminal", "open", run, *config, "--", "true"],
                         ["terminal", "send", run, "0001", "--text", "q", *config],
                         ["terminal", "resize", run, "0001", "--cols", "80", "--rows", "24", *config],
                         ["terminal", "capture", run, "0001", *config]):
                with self.subTest(argv[:2]):
                    out = self.run_cli("--json", *argv)
                    self.assertEqual(out.returncode, vmctl.EXIT_FAILED, out.stderr)
                    result = json.loads(out.stdout)
                    self.assertEqual(result["operation"], " ".join(argv[:2]))
                    self.assertEqual(result["status"], "environment_failure")
                    self.assertEqual({f["code"] for f in result["findings"]}, {"config_missing"})

    def test_worker_create_takes_a_bounded_wait(self):
        args = vmctl.parser().parse_args(["worker", "create", "linux", "--revision", "x", "--wait", "30"])
        self.assertEqual(args.wait, 30)
        self.assertIsNone(vmctl.parser().parse_args(["worker", "create", "linux", "--revision", "x"]).wait)
        out = self.run_cli("worker", "create", "linux", "--revision", "x", "--wait", "-1")
        self.assertEqual(out.returncode, 2)
        self.assertIn("--wait", out.stderr)

    def test_verify_is_implemented(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self.run_cli("--json", "verify", "--revision", "HEAD", "--config", str(Path(tmp) / "absent.toml"))
            self.assertEqual(out.returncode, vmctl.EXIT_FAILED, out.stderr)
            result = json.loads(out.stdout)
            self.assertEqual((result["operation"], result["status"]), ("verify", "environment_failure"))
            self.assertEqual({f["code"] for f in result["findings"]}, {"config_missing"})

    def test_gate_is_implemented(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self.run_cli("--json", "gate", "--issue", "69", "--revision", "HEAD",
                               "--config", str(Path(tmp) / "absent.toml"))
            self.assertEqual(out.returncode, vmctl.EXIT_FAILED, out.stderr)
            result = json.loads(out.stdout)
            self.assertEqual((result["operation"], result["status"]), ("gate", "environment_failure"))
            self.assertEqual({f["code"] for f in result["findings"]}, {"config_missing"})
        self.assertIn("gate", vmctl.CAPABILITIES)

    def test_a_damaged_registry_is_not_taken_for_an_earlier_controller_s(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(config=None)
            for text, advice in (('{"schema": ', "damaged"), ('{"schema": "busybee.vm.registry/v1"}', "earlier")):
                Path(tmp, "registry.json").write_text(text)
                with self.subTest(text), mock.patch.object(vmctl, "load_config", return_value={}), \
                        mock.patch.object(vmctl, "resolve_tart", return_value=("tart", "config")), \
                        mock.patch.object(contracts, "state_dir", return_value=Path(tmp)):
                    _, failed = vmctl.connect(Path(tmp), args, None, "status")
                [found] = failed["findings"]
                self.assertEqual(found["code"], "registry_invalid")
                self.assertIn(advice, found["message"])

    def test_a_macos_template_is_built_and_validated_inside_the_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = {"state_dir": tmp, "deadlines": {"run": 0}}
            other = lease.Slot(tmp).try_hold()
            self.addCleanup(other.close)
            for action in ("build", "validate"):
                args = argparse.Namespace(name="macos", action=action, candidate="x", arch="arm64", config=None)
                with self.subTest(action), mock.patch.object(contracts, "state_dir", return_value=Path(tmp)), \
                        mock.patch.object(vmctl, "connect", return_value=((config, mock.Mock(), mock.Mock()), None)):
                    result = vmctl.template_operation(Path(tmp), args, mock.Mock())
                self.assertEqual([f["code"] for f in result["findings"]], ["lease_wait_timeout"])

    def test_template_operations_need_a_valid_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self.run_cli("--json", "template", "build", "linux", "--arch", "aarch64",
                               "--config", str(Path(tmp) / "absent.toml"))
        self.assertEqual(out.returncode, vmctl.EXIT_FAILED, out.stderr)
        result = json.loads(out.stdout)
        self.assertEqual(result["status"], "environment_failure")
        self.assertIn("config_missing", {f["code"] for f in result["findings"]})

    def test_worker_operations_need_a_valid_config(self):
        run_id = contracts.new_run_id()
        with tempfile.TemporaryDirectory() as tmp:
            absent = str(Path(tmp) / "absent.toml")
            for argv in (["worker", "create", "linux", "--revision", "HEAD"], ["worker", "reset", run_id],
                         ["worker", "destroy", run_id], ["exec", run_id, "--cwd", "/", "--timeout", "5"],
                         ["inspect", run_id], ["signal", run_id, "TERM", "42"], ["console", "capture", run_id],
                         ["collect", run_id], ["template", "prune", "linux"], ["status"], ["status", run_id],
                         ["status", run_id, "0001"], ["wait", run_id, "0001"], ["read", run_id, "0001", "stdout"],
                         ["export", run_id], ["exec", run_id, "--cwd", "/", "--detach"]):
                with self.subTest(argv):
                    out = self.run_cli("--json", *argv, "--config", absent)
                    self.assertEqual(out.returncode, vmctl.EXIT_FAILED, out.stderr)
                    self.assertIn("config_missing", {f["code"] for f in json.loads(out.stdout)["findings"]})

    def test_an_unknown_operation_is_a_usage_error(self):
        self.assertEqual(self.run_cli("frobnicate").returncode, 2)


if __name__ == "__main__":
    unittest.main()

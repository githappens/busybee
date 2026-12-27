"""Which VMs the controller owns.

A VM is claimed here before it is created and released after it is deleted,
so an interrupted controller can always find what it left behind. Every
mutating Tart call checks this registry; nothing else is ever touched.

The VM of a template operation or probe belongs to the process that claimed
it, which holds a lock on `claims/<name>` for as long as it runs. The kernel
drops that lock however the process ends, so a VM nobody uses any more is told
from one still in use without trusting a clock.
"""
import fcntl
import json
import os
from pathlib import Path

SCHEMA = "busybee.vm.registry/v2"
PREFIX = "busybee-lab-"
ROLES = ("candidate", "validation", "worker")


class Registry:
    def __init__(self, state):
        self.path = Path(state) / "registry.json"
        self.live = {}  # the lock descriptors of the VMs this process claimed for an operation

    def _edit(self, change):
        """Change the registry with every other controller process held off."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_suffix(".lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._load()
            change(data["vms"])
            self._save(data)

    def _claim_lock(self, name):
        return self.path.parent / "claims" / name

    def in_use(self, name):
        """Whether the process that claimed `name` for an operation still runs."""
        try:
            with open(self._claim_lock(name)) as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except FileNotFoundError:
            return False
        except BlockingIOError:
            return True
        return False

    def _load(self):
        if not self.path.exists():
            return {"schema": SCHEMA, "vms": {}}
        data = json.loads(self.path.read_text())
        if data.get("schema") != SCHEMA:
            raise ValueError(f"{self.path.name}: schema is not {SCHEMA}")
        return data

    def _save(self, data):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n")
        os.replace(tmp, self.path)

    def get(self, name):
        return self._load()["vms"].get(name)

    def owns(self, name):
        return name in self._load()["vms"]

    def entries(self):
        return self._load()["vms"]

    def claim(self, name, role, template, run_id, deadline, parent=None):
        """`parent` is the baseline VM a clone comes from."""
        if not name.startswith(PREFIX) or role not in ROLES:
            raise ValueError(f"refusing to claim {name!r} as {role!r}")
        def add(vms):
            if name in vms:
                raise ValueError(f"{name} is already claimed")
            if role != "worker":  # a worker outlives the command that made it
                path = self._claim_lock(name)
                path.parent.mkdir(exist_ok=True)
                self.live[name] = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
                fcntl.flock(self.live[name], fcntl.LOCK_EX)
            vms[name] = {"role": role, "template": template, "run_id": run_id,
                         "deadline": deadline, "parent": parent}
        self._edit(add)

    def release(self, name):
        self._edit(lambda vms: vms.pop(name))
        self._claim_lock(name).unlink(missing_ok=True)
        if name in self.live:
            os.close(self.live.pop(name))

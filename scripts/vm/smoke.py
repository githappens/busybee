"""Smoke checks of the lab itself: two guests at once, and a guest without IP.

See docs/design/agent-lab.md §Smoke checks. `two_guests` is the setup a later
jobserver-sharing experiment starts from: two Linux workers of one revision,
each with a broker of its own, of which one is cut off and recovered while the
other keeps working. `vsock` checks the path such an experiment would use
between host and guest: a stream over virtio-vsock, before and after the guest
is suspended and restored, with the guest's IP networking down.
"""
from pathlib import Path
import re
import secrets
import socket
import tempfile
import time

import contracts
import registry
import template
import worker

BUILD = ("nix", "develop", "-c", "cargo", "build", "--bins")
# Seconds the neighbour's command keeps running while the other guest is cut off.
HOLD_S = 45
# An isolated pueued and state directory; busybee starts its own bzbd in them.
BROKER = """set -eu
d=$(mktemp -d /var/tmp/bzsmoke.XXXXXX); mkdir "$d/run" "$d/data" "$d/state"
cat > "$d/pueue.yml" <<EOF
shared:
  pueue_directory: $d/data
  runtime_directory: $d/run
  use_unix_socket: true
  unix_socket_path: $d/run/pueue.sock
EOF
export PUEUE_CONFIG_PATH="$d/pueue.yml" BUSYBEE_STATE_DIR="$d/state"
export PATH="$PWD/build/debug:$PATH"
pueued -c "$d/pueue.yml" >"$d/pueued.log" 2>&1 &
trap 'pkill -x bzbd || true; kill %1 || true; rm -rf "$d"' EXIT
for _ in $(seq 100); do [ -S "$d/run/pueue.sock" ] && break; sleep 0.1; done
"""
GATED = BROKER + """busybee -- sh -c 'printf "%s\\n" "$0" > /var/tmp/smoke-mark; sleep "$1"; cat /var/tmp/smoke-mark' "$MARK" "$HOLD"
"""
VSOCK_PORT = 4000
PROBE_DIR = "/var/tmp/busybee-probe"
ANSWER = re.compile(r"^(\S+) pid=(\d+) served=(\d+) addresses=(-?\d+)$")
# How each guest compiles the service and drops its network. The service is
# started detached first: the connection that asks does not survive the drop.
GUEST = {
    "linux": {"cc": f"nix develop path:{PROBE_DIR}#default -c cc",
              "down": "systemctl stop dhcpcd; for i in /sys/class/net/*; do i=${i##*/}; [ $i = lo ] || "
                      "{ ip addr flush dev $i; ip link set $i down; }; done"},
    "macos": {"cc": "/usr/bin/cc",
              "down": "for i in $(ifconfig -lu); do case $i in en*) sudo -n ipconfig set $i NONE; "
                      "sudo -n ifconfig $i down;; esac; done"},
}


class SmokeFailed(RuntimeError):
    pass


def marked(workers, run_id):
    """The mark in a guest, or None when it has none."""
    found = workers.exec(run_id, ["cat", "/var/tmp/smoke-mark"], "/", {}, 60)
    if found["status"] == "product_failure":
        return None
    if found["status"] != "success":  # says nothing about the file
        raise SmokeFailed(f"the mark of {run_id} could not be read: {found['summary']}")
    return (workers.state / found["data"]["stdout"]).read_text().strip()


def two_guests(workers, revision):
    """Two Linux workers of `revision`; one is cut off mid-command and reset."""
    op, steps, owned = "smoke", {}, []

    def need(step, result, **detail):
        if result["status"] != "success":
            raise SmokeFailed(f"{step}: {result['summary']}: "
                              + "; ".join(f["message"] for f in result["findings"]))
        steps[step] = {"status": "pass", **detail}
        return result["data"]

    def output(data):
        return (workers.state / data["stdout"]).read_text()

    def start(run_id, mark, hold):
        return workers.exec(run_id, ["nix", "develop", "-c", "bash", "-c", GATED], worker.CHECKOUT,
                            {"MARK": mark, "HOLD": str(hold)}, workers.config["deadlines"]["command"],
                            detach=True)["data"]["exec"]

    def until(what, check, seconds=300):
        end = time.monotonic() + seconds
        while not check():
            if time.monotonic() > end:
                raise SmokeFailed(f"{what} did not happen within {seconds}s")
            time.sleep(1)

    failure = None
    try:
        for label in ("a", "b"):
            data = need(f"create_{label}", workers.create("linux", revision))
            owned.append(data["run_id"])
        a, b = owned
        builds = {run: workers.exec(run, list(BUILD), worker.CHECKOUT, {}, workers.config["deadlines"]["scenario"],
                                    detach=True)["data"]["exec"] for run in owned}
        for label, run in zip("ab", owned):
            data = need(f"build_{label}", workers.wait(run, builds[run]))
            steps[f"build_{label}"]["elapsed_s"] = data["elapsed_s"]

        # Both brokers gate a command at once, and each guest sees only its own mark.
        held = {a: start(a, "guest-a", 600), b: start(b, "guest-b", HOLD_S)}
        until("both gated commands running", lambda: (marked(workers, a), marked(workers, b)) == ("guest-a", "guest-b"))
        steps["independent_state"] = {"status": "pass"}

        workers.tart.stop(workers._owned(a)[0])  # as if its power were cut
        cut = workers.wait(a, held[a])
        if cut["status"] == "success":
            raise SmokeFailed("the interrupted guest's command reported success")
        steps["interrupt_a"] = {"status": "pass", "command_status": cut["status"]}
        data = need("neighbour_undisturbed", workers.wait(b, held[b]))
        if output(data).strip().splitlines()[-1:] != ["guest-b"]:
            raise SmokeFailed("the neighbour's command lost its own state")

        # The cut-off guest is frozen with its evidence; collected, it is made again from the baseline.
        need("destroy_a", workers.destroy(a))
        owned.remove(a)
        data = need("recreate_a", workers.create("linux", revision))
        owned.insert(0, data["run_id"])
        if marked(workers, owned[0]) is not None:
            raise SmokeFailed("state of the interrupted guest reached its replacement")
        if marked(workers, b) != "guest-b":
            raise SmokeFailed("recovery disturbed the neighbour")
        need("reset_b", workers.reset(b))
        if marked(workers, b) is not None:
            raise SmokeFailed("a file survived the reset to the baseline")
        steps["clean_recreation"] = {"status": "pass"}
    except SmokeFailed as err:
        failure = str(err)
    finally:
        left = [run for run in owned if workers.destroy(run)["status"] != "success"]
    findings = [contracts.finding("smoke_failed", failure)] if failure else []
    findings += [contracts.finding("cleanup_incomplete", f"worker {run} was not removed") for run in left]
    return contracts.result(op, "environment_failure" if findings else "success",
                            "two guests failed the smoke check" if findings else
                            "two guests ran side by side; one was interrupted and replaced", findings,
                            {"revision": revision, "steps": steps})


def ask(path, timeout=10):
    """One round trip over the VM's vsock socket: (pid, served, addresses)."""
    nonce = secrets.token_hex(8)
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(timeout)
        # The state directory's path can be longer than a socket address
        # holds (104 bytes on macOS), so connect through a short link to it.
        with tempfile.TemporaryDirectory(dir="/tmp") as link:
            Path(link, "vm").symlink_to(path.parent)
            s.connect(f"{link}/vm/{path.name}")
        s.sendall(nonce.encode() + b"\n")
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(400)
            if not chunk:
                break
            data += chunk
    found = ANSWER.match(data.decode(errors="replace").strip())
    if not found or found[1] != nonce:
        raise OSError(f"the guest service answered {data!r}")
    return tuple(int(n) for n in found.groups()[1:])


def ask_until(path, seconds, ready=lambda answer: True):
    """The first acceptable answer; the time since the call that it took."""
    began, last = time.monotonic(), "no attempt"
    while time.monotonic() - began < seconds:
        try:
            answer = ask(path)
            if ready(answer):
                return answer, round(time.monotonic() - began, 2)
            last = f"the guest still has {answer[2]} IP address(es)"
        except OSError as err:
            last = str(err)
        time.sleep(0.5)
    raise SmokeFailed(f"no answer over vsock within {seconds}s: {last}")


def vsock(lab, name, manifest):
    """A disposable clone of the baseline answers over vsock with its network
    down, and again after it is suspended and restored."""
    op, checks = "probe", {}
    run_id = contracts.new_run_id()
    vm = f"{registry.PREFIX}val-{name}-{run_id}"
    cdir = template.candidate_dir(lab.state, name, manifest["candidate"])
    vdir = cdir / "probes" / run_id
    vdir.mkdir(parents=True)
    expires, step = lab._start(), "boot"
    path = lab.tart.vsock_path(vm, VSOCK_PORT)
    system = GUEST[name]
    status, findings = "success", []
    try:
        lab.reg.claim(vm, "validation", name, run_id, expires)
        lab.unmodified(manifest)
        lab.tart.clone(manifest["image"], vm)
        allocation = lab.config["worker"]
        lab.tart.allocate(vm, allocation["cpus"], allocation["memory_mib"])
        lab.tart.start(vm, vsock=VSOCK_PORT)
        g = lab._access(lab.lease(vm, lab._until(lab.config["deadlines"]["command"])), cdir, vdir / "known_hosts")
        g.wait(lab._until(lab.config["deadlines"]["command"]))
        checks[step] = {"status": "pass"}

        step = "service"
        g.run(f"mkdir -p {PROBE_DIR}", lab._bound("command"))
        for source in ("infra/vm/probe/vsock.c", "flake.nix", "flake.lock"):
            g.run(f"cat > {PROBE_DIR}/{source.rsplit('/', 1)[-1]}", lab._bound("command"),
                  stdin=(lab.repo / source).read_bytes())
        g.run(f"{system['cc']} -Wall -o {PROBE_DIR}/vsock {PROBE_DIR}/vsock.c", lab._bound("scenario"))
        g.run(f"nohup {PROBE_DIR}/vsock {VSOCK_PORT} > {PROBE_DIR}/log 2>&1 < /dev/null &", lab._bound("command"))
        (_, _, addresses), _ = ask_until(path, 30)
        checks[step] = {"status": "pass", "addresses": addresses}

        step = "without_ip"
        g.run(f"cat > {PROBE_DIR}/down", lab._bound("command"), stdin=system["down"].encode())
        g.run(f"nohup sh -c 'sleep 1; sh {PROBE_DIR}/down' > /dev/null 2>&1 < /dev/null &", lab._bound("command"))
        before, _ = ask_until(path, 60, lambda answer: answer[2] == 0)
        checks[step] = {"status": "pass", "addresses": 0}

        step = "suspend"
        lab.tart.suspend(vm)
        lab._wait_state(vm, "suspended", lab.config["deadlines"]["command"])
        checks[step] = {"status": "pass"}

        step = "restore"
        began = time.monotonic()
        lab.tart.start(vm, vsock=VSOCK_PORT)
        after, _ = ask_until(path, 60)
        if after[0] != before[0] or after[1] <= before[1]:
            raise SmokeFailed("the service is not the one that was suspended: the guest booted again")
        checks[step] = {"status": "pass", "same_process": True, "addresses": after[2],
                        "seconds_to_answer": round(time.monotonic() - began, 2)}
    except Exception as err:  # every failure ends in owned cleanup and a recorded result
        checks[step] = {"status": "fail", "reason": str(err)}
        status = "timeout" if isinstance(err, template.DeadlineExceeded) else "environment_failure"
        findings.append(contracts.finding(getattr(err, "code", "probe_failed"), f"{step}: {err}"))
    finally:
        findings += [contracts.finding("cleanup_incomplete", n) for n in lab._dispose(vm, vdir / "final-console.png")]
    if findings and status == "success":
        status = "environment_failure"
    report = {"platform": name, "tart_version": lab.tart.version(), "port": VSOCK_PORT, "checks": checks}
    template._write_json(vdir / "probe.json", report)
    return contracts.result(op, status, f"{name}: vsock round trip "
                            f"{'works across suspend and restore' if status == 'success' else 'failed'}", findings, report)

#!/usr/bin/env python3
"""Do builds in guests share the pool better with real tokens than with static grants? See README.md.

    guests.py run --bin-dir build/release --work build/study --out build/study/guests.jsonl
    guests.py report build/study/guests.jsonl

Starts two disposable Linux guests of the VM lab (docs/design/agent-lab.md) beside a pueued and bzbd of its own.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shlex
import signal
import statistics
import subprocess
import sys
import tempfile
import time

import analysis
import study

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(REPO / "scripts" / "vm"))
import contracts  # noqa: E402
import registry  # noqa: E402
import template  # noqa: E402
import vmctl  # noqa: E402
import worker  # noqa: E402

PORT = 4000
AT = "/var/lib/build/study"
SHELL = f"nix develop path:{AT}/tools#default -c nix shell --inputs-from path:{AT}/tools nixpkgs#cmake -c"
POLICIES = ("third", "vcpus", "pool")
NAMES = ("native", "g1", "g2")


def clone(stack, lab, manifest, expires):
    """Keep the per-VM claim until disposal, including a partial clone."""
    run_id = contracts.new_run_id()
    vm = f"{registry.PREFIX}val-linux-{run_id}"
    cdir = template.candidate_dir(lab.state, "linux", manifest["candidate"])
    evidence = cdir / "probes" / run_id
    evidence.mkdir(parents=True)

    def dispose():
        notes = lab._dispose(vm, evidence / "final-console.png")
        for note in notes:
            study.say(note)
        if lab.reg.owns(vm):
            raise RuntimeError(f"cleanup failed for {vm}: {notes}")

    lab.reg.claim(vm, "validation", "linux", run_id, expires, parent=manifest["image"])
    stack.callback(dispose)
    lab.unmodified(manifest)
    lab.tart.clone(manifest["image"], vm)
    return vm, cdir, evidence


class Guest:
    def __init__(self, stack, lab, manifest, expires, name, links, args, relay):
        self.lab, self.name, self.relay = lab, name, relay
        self.vm, cdir, evidence = clone(stack, lab, manifest, expires)
        lab.tart.allocate(self.vm, args.vcpus, lab.config["worker"]["memory_mib"])
        lab.tart.start(self.vm, vsock=PORT)
        self.ssh = lab._access(lab.lease(self.vm, lab._until(300)), cdir, evidence / "known_hosts")
        self.ssh.wait(lab._until(300))
        path = lab.tart.vsock_path(self.vm, PORT)
        link = Path(links, name)
        link.symlink_to(path.parent)
        self.socket = os.path.relpath(link / path.name)
        self.run(f"mkdir -p {AT}/tools")
        for source in (REPO / "flake.nix", REPO / "flake.lock", *(HERE / f for f in (
                "relay.c", "launcher.c", "study.py", "analysis.py"))):
            dest = "tools/" if source.parent == REPO else ""
            self.run(f"cat > {AT}/{dest}{source.name}", stdin=source.read_bytes())
        setup = f"cc -O2 -o relay relay.c && python3 study.py tree --work {AT} --name build --units {args.guest}"
        self.versions = json.loads(self.run(f"cd {AT} && {SHELL} sh -c {shlex.quote(setup)}", 1800))
        self.versions["os"] = self.run("nixos-version")
        if self.versions["cpus"] != args.vcpus:
            raise RuntimeError(f"{name}: unexpected CPU count: {self.versions}")
        self.run(f"cd {AT} || exit 1; nohup {SHELL} ./relay serve vsock:{PORT} > serve.log 2>&1 < /dev/null &")
        # A fresh guest corrects its clock for a minute. One offset per trial needs a steady one.
        self.run("sudo -n systemctl stop systemd-timesyncd")
        last = self.offset(wait=60)["offset_ns"]

        def steady():
            nonlocal last
            time.sleep(5)
            before, last = last, self.offset()["offset_ns"]
            return abs(last - before) < 50_000

        wait_for(steady, 180, f"{name}'s clock to settle")

    def run(self, command, seconds=60, stdin=None):
        return self.ssh.run(command, min(seconds, self.lab._remaining()), stdin=stdin)[1].strip()

    def offset(self, wait=0):
        until = time.monotonic() + wait
        while True:
            found = subprocess.run([self.relay, "time", self.socket], capture_output=True, text=True, timeout=15)
            if found.returncode == 0:
                return json.loads(found.stdout)
            if time.monotonic() >= until:
                raise RuntimeError(f"{self.name} does not answer: {found.stderr} {self.run(f'tail {AT}/serve.log')}")
            time.sleep(1)

    def clean(self):
        self.run(f"cd {AT} && {SHELL} cmake --build build/out --target clean && rm -f jobs.log", 300)


def guest_command(policy, guest, stats, pool, vcpus, build="cmake --build build/out"):
    command = f"cd {AT} && STUDY_LOG={AT}/jobs.log exec {build}"
    if policy == "pool":
        return ["--class", "jobserver", "--", "sh", "-c", 'exec "$0" run "$1" pool "$2" "$3" 2>"$4"',
                str(guest.relay), guest.socket, str(vcpus), command, str(stats)]
    cores = max(1, pool // 3) if policy == "third" else vcpus
    return ["--class", "static", "--cores", str(cores), "--", "sh", "-c",
            'exec "$0" run "$1" static "$BUSYBEE_CORES" "$2" 2>"$3"', str(guest.relay), guest.socket,
            command + ' -j "$JOBS"', str(stats)]


def pool_status(broker):
    return json.loads(subprocess.run([broker.busybee, "status", "--json"], env=broker.env, capture_output=True,
                                     text=True, check=True, timeout=15).stdout)


def full(snapshot, pool):
    return snapshot["pool_size"] == snapshot["free"] == pool and snapshot["held"] == 0


def wait_for(predicate, seconds, description):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        result = predicate()
        if result:
            return result
        time.sleep(0.01)
    raise RuntimeError(f"timed out waiting for {description}")


# Two Ninja jobs finish their compiles but retain their slots until power
# loss. Wait for the first loan before Ninja checks for ready tokens.
VICTIM = """rule compile
  command = date +%s%N >> starts && c++ -std=c++20 -c $in -o $out && touch $out.ready && sleep 600
build a.o: compile build/src/unit_0.cpp
build b.o: compile build/src/unit_1.cpp
"""
READY = "python3 -c " + shlex.quote(
    'import os, select; fd = os.open(os.environ["MAKEFLAGS"].split("fifo:")[1], os.O_RDONLY); '
    'select.select([fd], [], [], 30)[0] or exit("no first loan"); os.execvp("ninja", ["ninja", "-f", "cut.ninja"])')


def interrupt(broker, victim, start, gate, pool, offset):
    """Only the victim borrows until recovery is observed. Two admitted
    survivors keep the queued exclusive from draining the returned bytes."""
    def states():
        status = pool_status(broker)
        return status, {lease["label"]: lease["state"] for lease in status["leases"]}

    def running():
        status, leases = states()
        return all(leases.get(n) == "running" for n in NAMES) and status["free"] < pool

    wait_for(running, 60, "three running builds and a loan")
    starts = victim.run(f"cd {AT} && timeout 60 sh -c 'until test -f a.o.ready && test -f b.o.ready; "
                        "do sleep 0.05; done' && cat starts", 70)
    waiter = start("exclusive", ["--class", "none", "--", "true"])

    def queued():
        status, leases = states()
        if leases.get("exclusive") == "queued" and all(leases.get(n) == "running" for n in NAMES):
            return status

    before = wait_for(queued, 30, "exclusive queued behind three builds")
    if before["free"] >= pool:
        raise RuntimeError(f"no loans at cut: {before}")

    def recovered():
        status = pool_status(broker)
        if full(status, pool):
            return time.time(), status

    cut = time.time()
    with ThreadPoolExecutor(1) as executor:
        observation = executor.submit(wait_for, recovered, 30, "full pool after the cut")
        victim.lab.tart.stop(victim.vm)
        stopped = time.time()
        restored, snapshot = observation.result()
    gate.touch()
    return dict(cut=cut, stopped=stopped, restored=restored, status_before=before, status_restored=snapshot,
                starts=[(int(t) - offset) / 1e9 for t in starts.splitlines()], exclusive_submitted=waiter.submitted)


def relay_stats(path):
    line = path.read_text().strip()
    if not line.startswith("relay: {"):
        raise RuntimeError(f"{path.name}: {line}")
    return json.loads(line.removeprefix("relay: "))


def trial(broker, guests, trees, policy, args, order, logs, cut=False):
    for tree in trees.values():
        subprocess.run(["cmake", "--build", tree / "out", "--target", "clean"], check=True,
                       stdout=subprocess.DEVNULL, timeout=300)
    for guest in guests.values():
        guest.clean()
    gate = logs / "resume"
    if cut:
        guests["g2"].run(f"cat > {AT}/cut.ninja", stdin=VICTIM.encode())
        gate.unlink(missing_ok=True)
    offsets = {name: g.offset() for name, g in guests.items()}
    lab = guests["g1"].lab
    builds, done, stats, loss = {}, {}, {}, {}

    def start(name, command):
        log = logs / f"{name}.log"
        log.unlink(missing_ok=True)
        builds[name] = study.Build(broker, None, name, ["--name", name, *command], log)
        return builds[name]

    def wait(name):
        b = builds[name]
        b.reader.join(lab._bound("scenario"))
        if b.reader.is_alive():
            raise RuntimeError(f"{name} timed out")
        if b.admitted is None or b.client.returncode != (1 if cut and name == "g2" else 0):
            detail = ""
            if name in guests:
                path = logs / f"{name}.stats"
                if path.exists():
                    detail = path.read_text()
                if not (cut and name == "g2"):
                    detail += guests[name].run(f"tail {AT}/serve.log")
            raise RuntimeError(f"{name} exited {b.client.returncode}: {''.join(b.messages)} {detail}")
        return b

    try:
        for name in order:
            if name == "native":
                command = ["--", "cmake", "--build", str(trees[name] / "out")]
            else:
                cmd = "cmake --build build/out"
                if cut and name == "g2":
                    cmd = READY
                command = guest_command(policy, guests[name], logs / f"{name}.stats", args.pool, args.vcpus, cmd)
            if cut and name != "g2":
                wrapper = ('until test -f "$0"; do sleep 0.05; done; end=$1; shift; '
                           '"$@" && python3 -c "import time; print(time.time())" > "$end"')
                command = ["--class", "jobserver", "--", "sh", "-c", wrapper, str(gate), str(logs / f"{name}.end"),
                           *command[command.index("--") + 1:]]
            start(name, command)
        if cut:
            loss = interrupt(broker, guests["g2"], start, gate, args.pool, offsets["g2"]["offset_ns"])
        else:
            time.sleep(args.late)
            short = ["--", "cmake", "--build", str(trees["short"] / "out")]
            start("short", short)
            wait("short")
            start("check", [*short, "--target", "dependent"])
        for name in builds:
            wait(name)
        offsets_after = {} if cut else {name: g.offset() for name, g in guests.items()}
        for name, b in builds.items():
            if name == "exclusive":
                continue
            if name in guests:
                stats[name] = relay_stats(logs / f"{name}.stats")
                if cut and name == "g2":
                    lost = stats[name]["ended_ns"] / 1e9
                    if (stats[name]["finished"] or not stats[name]["returned_at_end"] or lost < loss["cut"]
                            or loss["restored"] < lost
                            or len(loss["starts"]) != 2):
                        raise RuntimeError(f"invalid interruption: {stats[name]} {loss}")
                    done[name] = dict(submitted=b.submitted, admitted=b.admitted, exited=b.exited,
                                      jobs=[(s, lost) for s in loss["starts"]])
                    loss.update(lost=lost, recovery_s=loss["restored"] - min(lost, loss["stopped"]),
                                from_cut_s=loss["restored"] - loss["cut"])
                    continue
                lines = guests[name].run(f"cat {AT}/jobs.log").splitlines()
                done[name] = b.finish(offsets[name]["offset_ns"], lines)
            else:
                done[name] = b.finish()
            expected = {"native": args.native, "short": args.short, "check": 1}.get(name, args.guest)
            if len(done[name]["jobs"]) != expected:
                raise RuntimeError(f"{name} ran {len(done[name]['jobs'])} jobs, expected {expected}")
        after = pool_status(broker)
        if not full(after, args.pool) or after["leases"]:
            raise RuntimeError(f"pool did not end full and idle: {after}")
        if cut:
            admitted = builds["exclusive"].admitted
            ends = {n: float((logs / f"{n}.end").read_text()) for n in ("native", "g1")}
            ends["g2"] = max(loss["stopped"], loss["lost"])
            loss.update(build_ends=ends, exclusive_admitted=admitted, exclusive_after_last_s=admitted - max(ends.values()),
                        exclusive_after_clients_s=admitted - max(b["exited"] for b in done.values()),
                        exits={name: b.client.returncode for name, b in builds.items()})
        return dict(analysis.guest_trial(done, args.pool, args.vcpus, static=policy != "pool"),
                    offsets=offsets, offsets_after=offsets_after, stats=stats, status_after=after,
                    order=order, policy=policy, **loss)
    finally:
        for b in builds.values():
            if b.reader.is_alive():
                b.client.terminate()
                b.reader.join(15)
            b.client.stderr.close()


def run(args):
    host = vmctl.Host()
    root = args.root.resolve()
    ready, failed = vmctl.connect(root, argparse.Namespace(config=root / vmctl.DEFAULT_CONFIG, name="linux"),
                                  host, "probe")
    if failed:
        raise RuntimeError(json.dumps(failed))
    config, reg, tart = ready
    lab = worker.Workers(REPO, config, tart, reg, host.free_storage_gib, root=root)
    manifest, problems = lab.usable_baseline("linux")
    if problems:
        raise RuntimeError(json.dumps(problems))
    version = tart.version()
    if version != vmctl.TART_PIN["version"]:
        raise RuntimeError(f"unexpected Tart version: {version}")
    if args.vcpus is None:
        args.vcpus = config["worker"]["cpus"]
    if not 2 <= args.vcpus <= config["budget"]["cpus"]:
        raise ValueError("--vcpus must be at least two and fit the lab budget")
    if min(args.pool, args.native, args.guest - 1, args.short, args.repeat, args.late) <= 0:
        raise ValueError("use positive sizes, delay and repeats, with at least two guest units")
    for binary in ("busybee", "bzbd"):
        if not os.access(args.bin_dir / binary, os.X_OK):
            raise RuntimeError(f"missing executable {args.bin_dir / binary}")
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        logs = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=work)))
        launcher, relay = logs / "launcher", logs / "relay"
        for tool in (launcher, relay):
            subprocess.run(["cc", "-O2", "-o", tool, HERE / f"{tool.name}.c"], check=True)
        trees = {n: study.make_tree(logs, n, getattr(args, n), launcher) for n in ("native", "short")}
        out = stack.enter_context(args.out.open("w"))

        def record(kind, **data):
            out.write(json.dumps({"record": kind, **data}) + "\n")
            out.flush()

        expires = lab._start()
        guests = {name: Guest(stack, lab, manifest, expires, name, logs, args, relay) for name in NAMES[1:]}
        broker = study.Broker(args.bin_dir, args.pool, 4)
        stack.callback(broker.close)
        record("setup", pool=args.pool, vcpus=args.vcpus, late=args.late, repeat=args.repeat,
               units={"native": args.native, "guest": args.guest, "short": args.short, "check": 1},
               busybee=study.version(broker.busybee, "--version"), tart=version,
               pueued=study.version("pueued", "--version"), **study.toolchain(),
               guests={n: g.versions for n, g in guests.items()}, cache="discard one pool warmup, clean objects each trial")
        trial(broker, guests, trees, "pool", args, NAMES, logs)
        for repeat in range(args.repeat):
            turn = repeat % 3
            order = NAMES[turn:] + NAMES[:turn]
            for policy in POLICIES[turn:] + POLICIES[:turn]:
                found = trial(broker, guests, trees, policy, args, order, logs)
                record("trial", repeat=repeat, **found)
                study.say(f"{repeat} {policy} {'-'.join(order)}: batch {found['batch_s']:.1f}s "
                          f"check {found['check_s']:.1f}s")
        record("interrupt", **trial(broker, guests, trees, "pool", args, NAMES, logs, cut=True))


def change(trials, key):
    medians = {p: statistics.median(t[key] for t in trials if t["policy"] == p) for p in POLICIES}
    best = min(("third", "vcpus"), key=medians.get)
    delta = medians["pool"] - medians[best]
    return best, delta, 100 * delta / medians[best]


def report(args):
    for i, path in enumerate(args.results, 1):
        setup, *trials, cut = map(json.loads, path.read_text().splitlines())
        if cut["record"] != "interrupt" or len(trials) != setup["repeat"] * len(POLICIES):
            raise ValueError(f"{path}: incomplete run")
        print(f"\nRun {i}, pool {setup['pool']}, {setup['vcpus']} vCPUs each. Medians in seconds unless marked.")
        print("| policy | n | batch | dependent done | native | g1 | g2 | short | check | max queue | jobs/s | "
              "mean jobs | peak jobs | peak g1 | peak g2 | s over pool | peak beyond implicit | max s over budget |")
        print("|" + "---|" * 18)
        for policy in POLICIES:
            group = [t for t in trials if t["policy"] == policy]

            def median(key):
                return statistics.median(t[key] for t in group)

            times = [statistics.median(t["builds"][n]["elapsed_s"] for t in group) for n in (*NAMES, "short", "check")]
            queue = statistics.median(max(b["queue_s"] for b in t["builds"].values()) for t in group)
            peaks = [max(t["guest_peaks"][n] for t in group) for n in NAMES[1:]]
            cells = [median("batch_s"), median("check_s"), *times, queue, median("jobs_per_s"), median("mean_running"),
                     max(t["peak_running"] for t in group), *peaks, median("over_pool_s"),
                     max(t["peak_beyond_implicit"] for t in group), max(t["over_budget_s"] for t in group)]
            print(f"| {policy} | {len(group)} | " + " | ".join(f"{n:.4f}" for n in cells) + " |")
        print("\n| granted cores by repeat | g1 | g2 |\n|---|---|---|")
        for policy in ("third", "vcpus"):
            group = [t for t in trials if t["policy"] == policy]
            grants = [", ".join(str(t["stats"][g]["limit"]) for t in group) for g in NAMES[1:]]
            print(f"| {policy} | {grants[0]} | {grants[1]} |")
        print("\n| pool minus best static | static | change s | change % |\n|---|---|---|---|")
        for key in ("batch_s", "check_s"):
            best, delta, percent = change(trials, key)
            print(f"| {key} | {best} | {delta:+.4f} | {percent:+.4f} |")
        stats = [s for t in trials if t["policy"] == "pool" for s in t["stats"].values()]
        for key in ("moved", "most_held", "cpu_s"):
            print(f"relay {key}: {study.spread([s[key] for s in stats])}")
        waits = [sorted(s["wait_ns"]) for s in stats]
        for label, percentile in (("median", 50), ("p95", 95)):
            values = [w[len(w) * percentile // 100] / 1e6 if w else 0.0 for w in waits]
            print(f"relay wait_ms_{label}: {study.spread(values)}")
        trips = [o["round_trip_ns"] / 1e3 for t in trials for o in t["offsets"].values()]
        print(f"vsock round trip, best of 20: {study.spread(trips)} us")
        drift = max(abs(t["offsets_after"][g]["offset_ns"] - t["offsets"][g]["offset_ns"])
                    for t in trials for g in NAMES[1:])
        print(f"largest absolute offset change: {drift} ns")
        print("\n| held at cut | recovery s | from stop request s | free at end | exclusive after last build s | after clients s | "
              "peak beyond implicit | exits |")
        print("|---|---|---|---|---|---|---|---|")
        print(f"| {cut['stats']['g2']['returned_at_end']} | {cut['recovery_s']:.6f} | {cut['from_cut_s']:.6f} "
              f"| {cut['status_after']['free']} "
              f"| {cut['exclusive_after_last_s']:.6f} | {cut['exclusive_after_clients_s']:.6f} "
              f"| {cut['peak_beyond_implicit']} | {cut['exits']} |")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ops = parser.add_subparsers(dest="op", required=True)
    go = ops.add_parser("run")
    go.add_argument("--bin-dir", type=Path, required=True)
    go.add_argument("--work", type=Path, required=True)
    go.add_argument("--out", type=Path, required=True)
    go.add_argument("--root", type=Path, default=REPO, help="the checkout whose build/vm holds the lab")
    go.add_argument("--pool", type=int, default=os.cpu_count())
    go.add_argument("--vcpus", type=int)
    go.add_argument("--native", type=int, default=220)
    go.add_argument("--guest", type=int, default=120)
    go.add_argument("--short", type=int, default=24)
    go.add_argument("--late", type=float, default=4.0, help="seconds before the short build")
    go.add_argument("--repeat", type=int, default=9)
    show = ops.add_parser("report")
    show.add_argument("results", type=Path, nargs="+")
    args = parser.parse_args()
    if args.op == "run":
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        run(args)
    else:
        report(args)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""How builds that share busybee's jobserver share it: see README.md.

    study.py run --bin-dir build/release --work build/study --out build/study/results.jsonl
    study.py report build/study/results.jsonl

Starts a pueued and bzbd of its own in a temporary directory and never talks to
an installed busybee. Needs cmake, ninja >= 1.13 and a C++ compiler on PATH,
see README.md for the shell that has them.
"""
import argparse
import itertools
import json
import os
from pathlib import Path
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time

import analysis

HERE = Path(__file__).resolve().parent
UNIT = """#include <algorithm>
#include <map>
#include <string>
#include <vector>
int unit_@N@(const std::string &text) {
  std::map<std::string, std::vector<int>> seen;
  std::string word;
  for (char c : text) {
    if (c >= 'a' && c <= 'z')
      word += c;
    else
      seen[word].push_back(c - '0' + @N@), word.clear();
  }
  int total = 0;
  for (auto &[key, all] : seen) {
    std::sort(all.begin(), all.end());
    total += all.back() + static_cast<int>(key.size());
  }
  return total;
}
"""
CMAKE = """cmake_minimum_required(VERSION 3.20)
project(study CXX)
set(CMAKE_CXX_STANDARD 20)
set(CMAKE_BUILD_TYPE Release)
file(GLOB UNITS CONFIGURE_DEPENDS ${CMAKE_SOURCE_DIR}/unit_*.cpp)
add_library(units OBJECT ${UNITS})
add_library(dependent OBJECT EXCLUDE_FROM_ALL dependent.cpp)
"""


def say(text):
    print(f"study: {text}", file=sys.stderr, flush=True)


class Broker:
    """A pueued and bzbd in a directory of their own."""

    def __init__(self, bin_dir, pool, max_concurrent):
        self.dir = Path(tempfile.mkdtemp(prefix="bzst.", dir="/tmp"))  # short: it holds sockets
        for name in ("data", "run", "state"):
            (self.dir / name).mkdir()
        (self.dir / "pueue.yml").write_text(
            f"shared:\n  pueue_directory: {self.dir}/data\n  runtime_directory: {self.dir}/run\n"
            f"  use_unix_socket: true\n  unix_socket_path: {self.dir}/run/pueue.sock\n")
        (self.dir / "config.toml").write_text(f"pool_size = {pool}\nmax_concurrent = {max_concurrent}\n")
        self.busybee = str(Path(bin_dir).resolve() / "busybee")
        inherited = {k: v for k, v in os.environ.items()
                     if not k.startswith(("BUSYBEE_", "PUEUE_")) and k not in ("MAKEFLAGS", "CARGO_MAKEFLAGS", "MFLAGS")}
        self.env = {**inherited, "PATH": f"{Path(bin_dir).resolve()}:{inherited['PATH']}",
                    "PUEUE_CONFIG_PATH": f"{self.dir}/pueue.yml", "BUSYBEE_STATE_DIR": f"{self.dir}/state",
                    "BUSYBEE_CONFIG": f"{self.dir}/config.toml"}
        with open(self.dir / "pueued.log", "wb") as log:
            self.pueued = subprocess.Popen(["pueued", "-c", f"{self.dir}/pueue.yml"], stdout=log, stderr=log,
                                           env=self.env)
        try:
            until = time.monotonic() + 20
            while not (self.dir / "run/pueue.sock").exists():
                if time.monotonic() > until or self.pueued.poll() is not None:
                    raise RuntimeError(f"pueued did not start: {(self.dir / 'pueued.log').read_text()}")
                time.sleep(0.05)
            # The first client starts bzbd, so no trial pays for that.
            subprocess.run([self.busybee, "--class", "shared", "--", "true"], env=self.env, capture_output=True,
                           check=True)
            self.status = json.loads(subprocess.run([self.busybee, "status", "--json"], env=self.env,
                                                    capture_output=True, text=True, check=True).stdout)
        except BaseException:
            self.close()
            raise

    def close(self):
        # Only the daemons of this state directory: bzbd records its pid there.
        for pid_file in (self.dir / "state").glob("*.pid"):
            try:
                os.kill(int(pid_file.read_text().split()[0]), signal.SIGTERM)
            except (ProcessLookupError, ValueError):
                pass
        self.pueued.terminate()
        self.pueued.wait(timeout=20)
        shutil.rmtree(self.dir, ignore_errors=True)


class Build:
    """One client: when it was submitted, admitted and exited, and its jobs."""

    def __init__(self, broker, tree, name, command, log):
        self.name, self.tree, self.log = name, tree, log
        self.admitted = self.exited = None
        self.messages = []
        self.submitted = time.time()
        self.client = subprocess.Popen([broker.busybee, *command], env={**broker.env, "STUDY_LOG": str(log)},
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.reader = threading.Thread(target=self.read)
        self.reader.start()

    def read(self):
        for line in self.client.stderr:
            if self.admitted is None and "busybee: running" in line:
                self.admitted = time.time()
            self.messages.append(line)
        self.client.wait()
        self.exited = time.time()

    def finish(self, offset_ns=0, lines=None):
        self.reader.join()
        if self.client.returncode != 0 or self.admitted is None:
            raise RuntimeError(f"{self.name} exited {self.client.returncode}: {''.join(self.messages)}")
        jobs = []
        if lines is None:
            lines = self.log.read_text().splitlines()
        for line in lines:
            start, end = line.split()
            jobs.append(((int(start) - offset_ns) / 1e9, (int(end) - offset_ns) / 1e9))
        return {"submitted": self.submitted, "admitted": self.admitted, "exited": self.exited, "jobs": sorted(jobs)}


def make_tree(work, name, units, launcher):
    tree = work / name
    (tree / "src").mkdir(parents=True, exist_ok=True)
    for n in range(units):
        (tree / "src" / f"unit_{n}.cpp").write_text(UNIT.replace("@N@", str(n)))
    (tree / "src" / "dependent.cpp").write_text(UNIT.replace("@N@", "0"))
    (tree / "src" / "CMakeLists.txt").write_text(CMAKE)
    subprocess.run(["cmake", "-G", "Ninja", "-S", str(tree / "src"), "-B", str(tree / "out"),
                    f"-DCMAKE_CXX_COMPILER_LAUNCHER={launcher}"], check=True, stdout=subprocess.DEVNULL)
    return tree


def command(policy, role, tree, pool, target=None):
    """The client's arguments. `split` gives every build a fixed third; `reserve`
    gives one only to the short build and the check that waits for it."""
    build = ["cmake", "--build", str(tree / "out")] + (["--target", target] if target else [])
    third = str(max(1, pool // 3))
    if policy == "serial":
        return ["--class", "none", "--", *build, "-j", str(pool)]
    if policy == "split" or policy == "reserve" and role == "short":
        # What busybee granted, which a busy pool can make less than was asked for.
        return ["--class", "static", "--cores", third, "--", "sh", "-c", 'exec "$@" -j "$BUSYBEE_CORES"', "sh", *build]
    return ["--", *build]


def trial(broker, trees, plan, policy, pool, offset, logs):
    """Launch `plan` [(name, role)] in order, `offset` seconds apart."""
    builds, dependent = {}, {}
    for name, role in plan:
        subprocess.run(["cmake", "--build", str(trees[name] / "out"), "--target", "clean"], check=True,
                       stdout=subprocess.DEVNULL)
    began = time.time()

    def then_check(build):
        build.reader.join()
        log = logs / f"{build.name}-dependent.log"
        log.unlink(missing_ok=True)
        dependent["build"] = Build(broker, build.tree, "dependent",
                                   command(policy, "short", build.tree, pool, "dependent"), log)
    waiters = []
    for i, (name, role) in enumerate(plan):
        if i and offset:
            time.sleep(offset)
        log = logs / f"{name}.log"
        log.unlink(missing_ok=True)
        builds[name] = Build(broker, trees[name], name, command(policy, role, trees[name], pool), log)
        if role == "short":
            waiters.append(threading.Thread(target=then_check, args=(builds[name],)))
            waiters[-1].start()
    for waiter in waiters:
        waiter.join()
    done = {name: b.finish() for name, b in builds.items()}
    result = analysis.trial(done, pool)
    if dependent:
        check = dependent["build"].finish()
        # From the short build's submission, as a person waiting for the check sees it.
        result["check_s"] = check["jobs"][-1][1] - done["short"]["submitted"]
        result["check_queue_s"] = check["admitted"] - check["submitted"]
        result["batch_s"] = max(result["batch_s"], check["jobs"][-1][1] - min(b["submitted"] for b in done.values()))
    result["raw"] = {name: {**b, "jobs": [[round(s - began, 4), round(e - began, 4)] for s, e in b["jobs"]],
                            **{k: round(b[k] - began, 4) for k in ("submitted", "admitted", "exited")}}
                     for name, b in done.items()}
    return result


def plans(args):
    """Every trial, with policies next to each other so drift hits all alike."""
    solo = [("solo-equal", [("a", "equal")]), ("solo-long", [("x", "long")]), ("solo-short", [("short", "short")])]
    equal = [("equal", [(n, "equal") for n in order]) for order in itertools.permutations("abc")]
    roles = {"x": "long", "y": "long", "short": "short"}
    late = [("short", [(n, roles[n]) for n in order]) for order in itertools.permutations(roles)]
    for repeat in range(args.repeat):
        for scenario, plan in solo:
            if "solo" in args.scenario:
                yield repeat, scenario, plan, "shared", 0.0
        for offset in args.offset:
            for scenario, plan in equal + late:
                if scenario not in args.scenario:
                    continue
                policies = [p for p in args.policy if p != "reserve" or scenario == "short"]
                turn = repeat % len(policies)
                for policy in policies[turn:] + policies[:turn]:
                    yield repeat, scenario, plan, policy, offset


def version(*argv):
    done = subprocess.run(argv, capture_output=True, text=True, check=True)
    return (done.stdout or done.stderr).strip().splitlines()[0]


def toolchain():
    ninja = version("ninja", "--version")
    if tuple(map(int, ninja.split(".")[:2])) < (1, 13):
        raise RuntimeError(f"Ninja {ninja} lacks jobserver support, need 1.13 or newer")
    return dict(cpus=os.cpu_count(), compiler=version("c++", "--version"), cc=version("cc", "--version"),
                ninja=ninja, cmake=version("cmake", "--version"))


def run(args):
    pool = args.pool or os.cpu_count()
    work, out = args.work.resolve(), args.out.resolve()
    logs = work / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    launcher = work / "launcher"
    subprocess.run(["cc", "-O2", "-o", str(launcher), str(HERE / "launcher.c")], check=True)
    sizes = {"a": args.equal, "b": args.equal, "c": args.equal, "x": args.long, "y": args.long, "short": args.short}
    trees = {name: make_tree(work, name, units, launcher) for name, units in sizes.items()}
    broker = Broker(args.bin_dir, pool, args.max_concurrent)
    try:
        header = {"record": "setup", "pool": pool, "max_concurrent": args.max_concurrent, "units": sizes,
                  "cpus": os.cpu_count(), "system": f"{os.uname().sysname} {os.uname().release} {os.uname().machine}",
                  "busybee": version(broker.busybee, "--version"), "ninja": version("ninja", "--version"),
                  "cmake": version("cmake", "--version"), "compiler": version("c++", "--version"),
                  "broker_status": broker.status}
        planned = list(plans(args))
        with open(out, "w") as results:
            results.write(json.dumps(header) + "\n")
            for name in trees:  # file caches, compiler pages: no trial is the first to touch them
                trial(broker, trees, [(name, "equal")], "shared", pool, 0.0, logs)
            for n, (repeat, scenario, plan, policy, offset) in enumerate(planned):
                order = [name for name, _ in plan]
                found = trial(broker, trees, plan, policy, pool, offset, logs)
                for name, build in found["raw"].items():
                    if len(build["jobs"]) != sizes[name]:
                        raise RuntimeError(f"{name} ran {len(build['jobs'])} jobs, not {sizes[name]}")
                results.write(json.dumps({"record": "trial", "repeat": repeat, "scenario": scenario, "policy": policy,
                                          "offset": offset, "order": order, "load": os.getloadavg()[0], **found}) + "\n")
                results.flush()
                say(f"{n + 1}/{len(planned)} {scenario} {policy} {'-'.join(order)} +{offset}s: {found['batch_s']:.1f}s")
    finally:
        broker.close()


def spread(values):
    values = sorted(values)
    if len(values) < 2:
        return f"{values[0]:.2f}" if values else "-"
    quarters = statistics.quantiles(values, n=4, method="inclusive")
    return f"{quarters[1]:.2f} [{quarters[0]:.2f}, {quarters[2]:.2f}]"


def report(args):
    records = [json.loads(line) for path in args.results for line in open(path)]
    trials = [r for r in records if r["record"] == "trial"]
    alone = {}
    for scenario, name in (("solo-equal", "a"), ("solo-long", "x"), ("solo-short", "short")):
        found = [t["builds"][name]["elapsed_s"] for t in trials if t["scenario"] == scenario]
        if found:
            alone[scenario[5:]] = statistics.median(found)
            print(f"{scenario}: {spread(found)} s (n={len(found)})")
    print("\nMedian [quartiles]. Slowdown is against the same build alone.\n")
    print("| scenario | policy | offset s | n | batch s | jobs/s | slowest / fastest build | short slowdown | check s | "
          "max queue s | longest wait for first job s | longest stall s | longest completion gap s | "
          "peak running |")
    print("|" + "---|" * 14)
    keys = sorted({(t["scenario"], t["policy"], t["offset"]) for t in trials if not t["scenario"].startswith("solo")})
    for key in keys:
        group = [t for t in trials if (t["scenario"], t["policy"], t["offset"]) == key]
        def each(f):
            return spread([f(t) for t in group])
        ratio = each(lambda t: max(b["elapsed_s"] for b in t["builds"].values())
                     / min(b["elapsed_s"] for b in t["builds"].values())) if key[0] == "equal" else "-"
        short = key[0] == "short"
        print(f"| {key[0]} | {key[1]} | {key[2]} | {len(group)} | {each(lambda t: t['batch_s'])} | "
              f"{each(lambda t: t['jobs_per_s'])} | {ratio} | "
              f"{each(lambda t: t['builds']['short']['elapsed_s'] / alone['short']) if short and 'short' in alone else '-'} | "
              f"{each(lambda t: t['check_s']) if short else '-'} | "
              f"{each(lambda t: max(b['queue_s'] for b in t['builds'].values()))} | "
              f"{max(b['first_job_s'] for t in group for b in t['builds'].values()):.2f} | "
              f"{max(b['longest_stall_s'] for t in group for b in t['builds'].values()):.2f} | "
              f"{max(b['longest_completion_gap_s'] for t in group for b in t['builds'].values()):.2f} | "
              f"{max(t['peak_running'] for t in group)} |")
    print("\nSubmission to last job, by launch order. The short build is left out.\n")
    print("| scenario | policy | offset s | first s | second s | third s |\n|---|---|---|---|---|---|")
    for key in keys:
        times = [[t["builds"][n]["elapsed_s"] for n in t["order"] if n != "short"] for t in trials
                 if (t["scenario"], t["policy"], t["offset"]) == key]
        cells = [spread(column) for column in zip(*times)]
        print(f"| {' | '.join(map(str, key))} | {' | '.join(cells + ['-'] * (3 - len(cells)))} |")
    print("\nShare of all running jobs by launch position while every build still had work, shared policy, equal builds:\n")
    print("| offset s | span | first | second | third | largest / smallest |\n|---|---|---|---|---|---|")
    for offset in sorted({t["offset"] for t in trials if t["scenario"] == "equal"}):
        for span in ("share_startup", "share_sustained"):
            group = [t for t in trials if t["scenario"] == "equal" and t["policy"] == "shared" and t["offset"] == offset
                     and span in t]
            if group:
                position = [spread([t[span][t["order"][i]] for t in group]) for i in range(3)]
                ratio = spread([max(t[span].values()) / max(min(t[span].values()), 1e-9) for t in group])
                print(f"| {offset} | {span[6:]} | {' | '.join(position)} | {ratio} |")
    lags = [b["exit_lag_s"] for t in trials for b in t["builds"].values()]
    implicit = [sum(b["implicit_seconds"] for b in t["builds"].values()) / t["batch_s"] for t in trials
                if t["policy"] == "shared" and t["scenario"] in ("equal", "short")]
    print(f"\nLast job done to client exit: {spread(lags)} s. Jobs on implicit slots, mean over a shared trial: "
          f"{spread(implicit)}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ops = parser.add_subparsers(dest="op", required=True)
    tree = ops.add_parser("tree", help="prepare a guest build tree and compiler launcher")
    tree.add_argument("--work", type=Path, required=True)
    tree.add_argument("--name", required=True)
    tree.add_argument("--units", type=int, required=True)
    go = ops.add_parser("run")
    go.add_argument("--bin-dir", type=Path, required=True, help="the busybee and bzbd to study")
    go.add_argument("--work", type=Path, required=True, help="build trees; reused by a later run")
    go.add_argument("--out", type=Path, required=True)
    go.add_argument("--pool", type=int, help="tokens; default the host's logical cores")
    go.add_argument("--max-concurrent", type=int, default=4)
    go.add_argument("--equal", type=int, default=160, help="jobs of each equal build")
    go.add_argument("--long", type=int, default=220)
    go.add_argument("--short", type=int, default=24)
    go.add_argument("--repeat", type=int, default=2)
    go.add_argument("--offset", type=float, nargs="+", default=[0.0, 2.0], help="seconds between launches")
    go.add_argument("--scenario", nargs="+", default=["solo", "equal", "short"], choices=("solo", "equal", "short"))
    go.add_argument("--policy", nargs="+", default=["shared", "serial", "split", "reserve"],
                    choices=("shared", "serial", "split", "reserve"))
    show = ops.add_parser("report")
    show.add_argument("results", type=Path, nargs="+")
    args = parser.parse_args()
    if args.op == "tree":
        work = args.work.resolve()
        work.mkdir(parents=True, exist_ok=True)
        launcher = work / "launcher"
        subprocess.run(["cc", "-O2", "-o", launcher, HERE / "launcher.c"], check=True)
        make_tree(work, args.name, args.units, launcher)
        print(json.dumps(toolchain()))
        return
    run(args) if args.op == "run" else report(args)


if __name__ == "__main__":
    main()

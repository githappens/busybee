# How builds share the jobserver

The study behind [#138](https://github.com/githappens/busybee/issues/138): when several builds draw on busybee's token
pool, does the order they start in materially delay the work that unblocks the next step?

## Run it

The runner starts a `pueued` and `bzbd` of its own in a temporary directory, so it needs no existing daemon and disturbs
none. Use a host that is otherwise idle.

```sh
nix develop -c cargo build --release --bins
nix develop -c nix shell --inputs-from . nixpkgs#cmake -c \
  python3 tests/studies/jobserver/study.py run --bin-dir build/release --work build/study --out build/study/results.jsonl
nix develop -c python3 tests/studies/jobserver/study.py report build/study/results.jsonl
```

`--pool` sets the tokens, by default one per logical core. Pass the number of cores the host really gives to a parallel
build if that is lower: a power-saving mode or a container can hold it below the core count, and a pool above it
measures the operating system's scheduler instead of the jobserver. `--equal`, `--long`, `--short`, `--repeat` and
`--offset` size it. Every line of the results file is one trial with its raw job intervals, so the report can be
recomputed.

## What it runs

Every job compiles the same small C++ translation unit to an object of its own. The jobs of a build do not depend on each
other, so a build has ready work from its admission until its last job starts, and any time in that span without a running
job is contention or startup. The object files are removed before each trial; the first trials only warm caches and are
discarded.

- **equal**: three builds of the same size, launched in all six orders.
- **short**: two long builds and a short one, launched in all six orders. When the short build's client returns, a
  dependent job is submitted, as a person or script waiting for it would.
- **solo**: each kind of build alone.

| Policy | What the clients ask for |
|---|---|
| `shared` | `busybee -- cmake --build`: today's default, all builds on the pool |
| `serial` | `--class none`: one build at a time, first come first served |
| `split` | `--class static --cores <pool / 3>` and `-j "$BUSYBEE_CORES"`: at most a fixed third for every build |
| `reserve` | the same request for the short build and its dependent only; the long builds stay on the pool |

All four use flags busybee already has. `split` is the equal-share reference; `reserve` is the smallest mitigation: it
needs no scheduler change, only a caller that knows its build is urgent.

A launcher records when each compile starts and ends. The client's own messages give submission and admission. `ninja`
runs one job on its implicit slot and takes a token for each further one, so a build's token time is its running jobs less
one. Running jobs are not CPU use: a pool of 18 admits up to 18 jobs plus one per build.

## Threshold

Fixed before the measured runs. Small functional trials came first, to test the runner, then solo builds and one round
of `shared` trials, to choose the size of a job and of the pool. The threshold did not change after them.

The current policy has a **material cost** if any of these holds over the medians of the repeated trials:

1. **Persistent imbalance.** Between equal builds, past the first two seconds of overlap, the largest share of running
   jobs is at least 1.5 times the smallest, and the slowest build takes at least 1.25 times as long as the fastest.
2. **Late critical path.** The dependent job finishes at least 25 % and at least 2 s later than under `reserve` or `split`.
3. **Starvation.** After its first job, a build with ready work goes more than 2 s without running any.

An imbalance only in the first two seconds is a launch advantage, not a cost.

A mitigation is **worth having** if it removes that cost, the whole batch takes at most 5 % longer, and no other build
takes more than 10 % longer. A scheduler change is proposed only if no existing flag does the same.

## Guests

The study behind [#146](https://github.com/githappens/busybee/issues/146): can builds in local VMs share the host's
pool with better use of the CPU, or shorter waits, than with a fixed grant for each? Needs the VM lab
([agent-lab.md](../../../docs/design/agent-lab.md)) with a promoted Linux baseline. Use the release binaries built
above. For a measured run with eight vCPUs per guest, use

```sh
nix develop -c nix shell --inputs-from . nixpkgs#cmake -c \
  python3 tests/studies/jobserver/guests.py run --bin-dir build/release --work build/study --vcpus 8 \
  --out build/study/guests.jsonl
nix develop -c python3 tests/studies/jobserver/guests.py report build/study/guests.jsonl
nix develop -c python3 -m unittest discover -s tests/studies/jobserver
```

Every trial runs a native build and one in each of two Linux guests, started together in rotating order, and four seconds
later a short native build with its dependent job. Every policy does the same work on the same private broker.

| Policy | What the guest builds ask for |
|---|---|
| `third` | a static grant of a third of the pool, and `-j` with what was granted |
| `vcpus` | a static grant of the guest's vCPUs, and `-j` with what was granted |
| `pool` | a jobserver lease; `relay.c` lends the pool's tokens to a jobserver inside the guest |

The native builds use the pool under all three.

The **relay** is a prototype. Its host side is an ordinary client of the lease's jobserver. Its guest side gives the build
a jobserver of its own and keeps one token ready in it. When a job takes that one it asks the host for another, and it
sends back what stays unused for 20 ms. It never lends more than the guest's vCPUs less one, because `ninja` runs one job
on its implicit slot. The host side counts what it has lent, so losing the guest returns every token at once. The guest
side ends the build when the host side goes away. `test_relay.py` checks that accounting on one machine.
After startup, Ninja looks for another token only when one of its own jobs ends. With one token ready,
a build under `pool` grows by at most one job per finished job. A static build starts at its full `-j`.
This startup difference counts against `pool`.

Host and guest talk over vsock. Job times in a guest come from its own clock, corrected by the offset measured before
each trial. The runner stops the guest's network time service and waits for its clock to settle before the first one. A second reading after each uninterrupted trial lets the report show the largest change; it does not adjust
job times. A token is permission to run one more job. It pins nothing to a core, and nothing stops a guest process that
ignores the jobserver. The guest's vCPU count is the only hard limit.

The last trial cuts one guest off while its build holds tokens and an exclusive request waits.

### Running and reading the guest study

For a small functional check, replace `--vcpus 8` in the run command with
`--pool 6 --vcpus 3 --native 12 --guest 8 --short 2 --late 0.25 --repeat 1`.
By default the study uses the lab's worker CPU and memory settings. The lab budget applies to each guest.
Allow twice the per-guest allocation in total and run no other lab guests during the study. Each guest needs
at least two vCPUs. Choose a pool size so that `pool / 3` fits within each guest's vCPUs.
Use `--root` to point to a checkout holding the lab if needed. The runner
claims two disposable validation clones like the lab's Linux vsock probe and disposes of each by name on exit.

For measurement choose sizes that keep the initial builds busy when the short build arrives. Run the whole set
twice with different output paths and give both files to `report`. Each file gets a separate table. A warmup
using `pool` precedes each set. The runner cleans objects before each trial, rotates both submission order and
policy order, and records the actual static grants (`stats` → `limit`), which can be smaller than requested.

- Times run from submission through the last job. Dependent completion starts at the **short** submission.
  Batch, throughput and running jobs include the dependent. The JSON lines keep the job intervals, submission,
  admission and client exit on the host clock in seconds. Queue delay ends at admission.
- The change rows subtract the faster static median for each measure. Negative means faster. Peaks are maxima
  over all repeats. Compare each guest peak with its vCPUs and “peak beyond implicit” with the pool. At each
  instant only a jobserver build running a job contributes an implicit slot. Static jobs count against their grant.
  Seconds over budget exclude those implicit jobs, while seconds over the pool include them.
- Relay CPU time and token waits are measured on the host. Each wait runs from receiving a request to taking
  a token. The raw waits are in nanoseconds. Clock correction uses the shortest of twenty round trips.
- The separate interruption uses two Ninja jobs in g2 that hold their slots after compiling. The other two builds
  wait inside their admitted leases so they cannot take returned tokens or let the exclusive drain them.
  Once both jobs hold slots and status shows a deficit and a queued exclusive, the runner cuts power to g2.
  It polls `busybee status --json` during the cut and releases the survivors only after observing the full pool.
  Recovery runs from the earlier of relay disconnect and stop completion to that observation. The table also gives
  the conservative interval from requesting the stop. Interruption job intervals include the deliberate hold
  through disconnect. The exclusive admission gap uses the end of each surviving build command and confirmed
  guest loss. Client exit is shown separately because the broker can report completion and admission together.
  Only g2 should exit nonzero. This prototype assumes the host relay can run its cleanup, including on SIGINT
  and SIGTERM. Killing that relay with SIGKILL is outside the experiment.

### Threshold

Fixed before the measured runs. Remote jobserver support is **worth designing** only if `pool`, against the better of
`third` and `vcpus` for each measure, over the medians of the repeated trials:

1. finishes the whole batch at least 10 % sooner, or finishes the dependent job at least 20 % and 2 s sooner; and
2. is not worse on the other of those two by more than 5 %; and
3. never runs more than the pool plus one implicit job for each build in progress; and
4. every token is back in the pool within 2 s of a lost guest's end, and the exclusive request starts only after the
   builds before it have ended.

The result must hold in a second run of the whole set. Otherwise static grants stay.

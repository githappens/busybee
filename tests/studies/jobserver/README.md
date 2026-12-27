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

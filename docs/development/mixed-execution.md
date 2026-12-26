# Reproducing mixed execution (#141)

Run from the workspace root with Nix flakes enabled. The dev shell supplies
Rust, pueued and GNU make 4.4 or newer. Use a temporary directory on a local
filesystem that supports Unix sockets, FIFOs and executable scripts. Its path
must fit a Unix socket address and contain no whitespace. Build the workspace
first so the client finds its sibling bzbd.

```sh
nix develop -c cargo build --workspace
nix develop -c cargo test -p bzb --test e2e_mixed -- --nocapture
nix develop -c cargo test -p bzb --lib monitor_distinguishes_exclusivity_grants_and_estimates
```

Look for six passing integration tests and one passing monitor test. Check
the output for skips too. Outside the dev shell the harness can skip tests
when pueued is absent or make is too old or missing.

The tests run Cargo-built clients with temporary `BUSYBEE_STATE_DIR`,
`BUSYBEE_CONFIG` and `PUEUE_CONFIG_PATH` settings. Each fixture starts its
own pueued and bzbd with private sockets and state. Reproduction leaves a
running broker and its tasks alone. The fixture removes its gates on unwind
and stops its daemons on drop.

## What to look for

- Two synthetic `make run` builds receive the same FIFO in `MAKEFLAGS`.
  Each holds three targets at a file gate. With one implicit job per make,
  four of six tokens are in use. A third client runs an unmatched command
  with `--fallback shared`. Its environment and status JSON report shared
  with zero cores. With `max_concurrent = 3`, the next shared request waits
  even with two free tokens.
- A direct `--class none` request waits behind both builds and a shared
  lease. The builds finish first, leaving all tokens free. The shared
  lease still blocks the exclusive request and the shared and build
  requests behind it. Each phase checks the preceding commands' end files
  at startup. No clock comparison is needed.
- Cancellation and SIGKILL of a blocking client cover both queue removal
  and running task cleanup. Queued cancellation uses a detached lease.
  Running cases cover shared and static tasks and check that the process
  group disappears. A shared child exits 37 and a shared parent continues
  after a nested exclusive command is refused. Each case checks for an
  empty queue and all tokens back before and after a fresh exclusive probe.
- Without fallback, a configured cargo stub runs shared, a go stub gets
  three cores via `GOMAXPROCS`, and an unknown command runs exclusively.
  Status JSON separates held tokens from estimated usage. The monitor
  widget test uses the in-memory test backend to check the lease descriptions.

For repeated runs and the workspace checks use the following commands.

```sh
for i in {1..10}; do
  nix develop -c cargo test -p bzb --test e2e_mixed -- --nocapture || exit 1
done
nix develop -c cargo fmt --all --check
nix develop -c cargo clippy --workspace --all-targets -- -D warnings
nix develop -c cargo test --workspace
```

## Results and limits

On macOS arm64, a local run passed all six integration tests in 24.33 seconds
and the monitor test passed separately. Linux was not tested locally.
The builds use synthetic jobs and the monitor test supplies the attributed
usage example. Live jobserver rows currently have no per-process estimate.
The tests make no claim about equal CPU shares. Policy research belongs to
#138 and static drain contention to #130.

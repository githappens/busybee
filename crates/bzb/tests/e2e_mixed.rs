//! Mixed real clients. Each command has a directory of its own under the
//! fixture root. A start checks its predecessors' end files at the command,
//! so even a brief overlap between two status snapshots fails the test.

mod common;

use std::{
    fs::{self, OpenOptions},
    io::Write,
    os::unix::{fs::FileTypeExt, process::ExitStatusExt},
    path::PathBuf,
    process::{Child, ExitStatus},
    time::{Duration, Instant},
};

use bzb_test_support::counter;
use common::{stderr, stdout, Busybee, PATIENCE};
use serde_json::Value;

const CONFIG: &str = "pool_size = 6\nmax_concurrent = 3\n";
const POOL: u32 = 6;
const FALLBACK: &[&str] = &["--fallback", "shared"];
const EXCLUSIVE: &[&str] = &["--class", "none"];
const STATIC: &[&str] = &["--class", "static", "--cores", "2"];

// The file is the gate. The delay only paces polling, including in make jobs.
const GATE: &str = "while test -f hold; do sleep 0.05; done";
const START: &str = r#"
set -eu
for prior in $PREDECESSORS; do
    test -f "../$prior/end" || { echo "overlapped $prior" >&2; exit 1; }
done
echo "$BUSYBEE_CLASS $BUSYBEE_CORES" > grant
echo "$$" > pid
echo "${MAKEFLAGS-}" > flags
: > start
"#;

struct Task {
    dir: PathBuf,
    client: Child,
}

impl Task {
    fn shell(b: &Busybee, name: &str, flags: &[&str], after: &str) -> Self {
        Self::spawn(b, name, flags, after, &["sh", "task"])
    }

    fn build(b: &Busybee, name: &str, after: &str) -> Self {
        let dir = b.tmp.path().join(name);
        counter::make_build_with(&dir, 3, GATE);
        // Record MAKEFLAGS inside make. All three jobs wait independently.
        let mut file = OpenOptions::new()
            .append(true)
            .open(dir.join("Makefile"))
            .unwrap();
        writeln!(
            file,
            ".PHONY: begin\n$(TARGETS): | begin\nbegin:\n\t@sh begin.sh\nrun:\n\t@touch end"
        )
        .unwrap();
        fs::write(dir.join("begin.sh"), START).unwrap();
        Self::spawn(b, name, FALLBACK, after, &["make", "run"])
    }

    fn spawn(b: &Busybee, name: &str, flags: &[&str], after: &str, argv: &[&str]) -> Self {
        let dir = b.tmp.path().join(name);
        fs::create_dir_all(&dir).unwrap();
        fs::write(dir.join("hold"), "").unwrap();
        fs::write(dir.join("task"), format!("{START}\n{GATE}\n: > end\n")).unwrap();
        let client = b
            .cmd(&["--name", name])
            .args(flags)
            .arg("--")
            .args(argv)
            .current_dir(&dir)
            .env("PREDECESSORS", after)
            .env_remove("BUSYBEE_LEASE")
            .env_remove("MAKEFLAGS")
            .env_remove("CARGO_MAKEFLAGS")
            .spawn()
            .expect("start busybee");
        Self { dir, client }
    }

    fn started(&self, b: &Busybee) {
        let name = self.dir.file_name().unwrap().to_str().unwrap();
        b.wait_for(&format!("{name} to start"), |s| {
            self.dir.join("start").exists()
                && s.leases
                    .iter()
                    .any(|l| l.label == name && l.state == "running")
        });
    }

    fn read(&self, file: &str) -> String {
        fs::read_to_string(self.dir.join(file))
            .unwrap()
            .trim()
            .to_owned()
    }

    fn release(&self) {
        fs::remove_file(self.dir.join("hold")).unwrap();
    }

    fn wait(&mut self) -> ExitStatus {
        let deadline = Instant::now() + PATIENCE;
        loop {
            if let Some(status) = self.client.try_wait().unwrap() {
                return status;
            }
            assert!(Instant::now() < deadline, "client stuck in {:?}", self.dir);
            std::thread::sleep(Duration::from_millis(25));
        }
    }

    fn kill_client(&mut self) {
        self.client.kill().unwrap();
        assert_eq!(self.wait().signal(), Some(libc::SIGKILL));
    }

    fn finish(mut self) {
        assert!(self.wait().success(), "{:?}", self.dir);
        assert!(self.dir.join("end").exists(), "{:?}", self.dir);
    }
}

impl Drop for Task {
    fn drop(&mut self) {
        // Release even a job that has yet to reach its gate on assertion failure.
        if let Err(e) = fs::remove_file(self.dir.join("hold")) {
            if e.kind() != std::io::ErrorKind::NotFound {
                eprintln!("opening gate in {:?}: {e}", self.dir);
            }
        }
        if let Err(e) = self.client.kill().and_then(|_| self.client.wait()) {
            eprintln!("reaping client in {:?}: {e}", self.dir);
        }
    }
}

fn queued(b: &Busybee, name: &str) -> u64 {
    b.wait_for(&format!("{name} to queue"), |s| {
        s.leases
            .iter()
            .any(|l| l.label == name && l.state == "queued")
    });
    let row = b
        .status()
        .unwrap()
        .leases
        .into_iter()
        .find(|l| l.label == name)
        .unwrap();
    assert_eq!(row.state, "queued");
    assert!(row.pueue_task_id.is_none());
    row.id
}

fn row<'a>(status: &'a Value, name: &str) -> &'a Value {
    status["leases"]
        .as_array()
        .unwrap()
        .iter()
        .find(|l| l["label"] == name)
        .unwrap_or_else(|| panic!("{name} missing from {status}"))
}

fn running(status: &Value, name: &str, class: &str, cores: Value) {
    let lease = row(status, name);
    assert_eq!(lease["state"], "running", "{status}");
    assert_eq!(lease["class"], class, "{status}");
    assert_eq!(lease.get("cores"), Some(&cores), "{status}");
}

fn fifo(task: &Task) -> PathBuf {
    let flags = task.read("flags");
    let path = flags
        .split_whitespace()
        .find_map(|f| f.strip_prefix("--jobserver-auth=fifo:"))
        .unwrap_or_else(|| panic!("no jobserver in {flags}"));
    assert!(fs::metadata(path).unwrap().file_type().is_fifo());
    PathBuf::from(path)
}

#[test]
#[serial_test::serial]
fn two_builds_and_shared_work_obey_the_limit_and_exclusive_fifo() {
    if !counter::available("make", (4, 4)) {
        return;
    }
    let Some(b) = Busybee::start_on(CONFIG) else {
        return;
    };
    let a = Task::build(&b, "a", "");
    a.started(&b);
    let second = Task::build(&b, "b", "");
    second.started(&b);
    let first = Task::shell(&b, "first", FALLBACK, "");
    first.started(&b);
    b.wait_for("three live targets in each build", |_| {
        [&a, &second]
            .iter()
            .all(|t| fs::read_dir(t.dir.join("markers")).unwrap().count() == 3)
    });
    let pipe = fifo(&a);
    assert_eq!(pipe, fifo(&second));
    assert_eq!(pipe.parent().unwrap(), b.state_dir());
    assert_eq!(first.read("grant"), "shared 0");

    let shared = Task::shell(&b, "shared", FALLBACK, "");
    queued(&b, "shared");
    let s = b.status_json();
    running(&s, "a", "jobserver", Value::Null);
    running(&s, "b", "jobserver", Value::Null);
    running(&s, "first", "shared", 0.into());
    // Each make has one implicit job. The other four jobs use FIFO tokens.
    assert_eq!(s["approx_in_use"], 4, "{s}");
    assert_eq!(s["held"], 0);
    assert_eq!(s["free"], 2);
    assert_eq!(row(&s, "shared")["class"], "shared");
    assert_eq!(row(&s, "shared")["state"], "queued");
    assert!(!shared.dir.join("start").exists());
    first.release();
    first.finish();
    shared.started(&b);
    assert_eq!(shared.read("grant"), "shared 0");

    let alone = Task::shell(&b, "alone", EXCLUSIVE, "a b shared");
    queued(&b, "alone");
    let later = Task::shell(&b, "later", FALLBACK, "alone");
    queued(&b, "later");
    let build = Task::build(&b, "build", "alone");
    queued(&b, "build");
    a.release();
    second.release();
    for task in [a, second] {
        let dir = task.dir.clone();
        task.finish();
        assert_eq!(counter::samples(&dir).len(), 3);
    }
    // Only the zero-grant lease still blocks the head, with two slots free.
    let s = b.status_json();
    running(&s, "shared", "shared", 0.into());
    assert_eq!(s["free"], POOL);
    for name in ["alone", "later", "build"] {
        assert_eq!(row(&s, name)["state"], "queued", "{s}");
    }
    shared.release();
    shared.finish();
    alone.started(&b);
    let s = b.status_json();
    running(&s, "alone", "none", POOL.into());
    assert_eq!(s["held"], POOL);
    assert_eq!(s["free"], 0);
    for name in ["later", "build"] {
        assert_eq!(row(&s, name)["state"], "queued", "{s}");
    }
    alone.release();
    alone.finish();
    later.started(&b);
    build.started(&b);
    let s = b.status_json();
    running(&s, "later", "shared", 0.into());
    running(&s, "build", "jobserver", Value::Null);
    later.release();
    build.release();
    later.finish();
    build.finish();
    b.assert_pool_idle(POOL);
}

fn gone(pid: i32) -> bool {
    // Signal zero checks existence only. Negative ids check a whole group.
    (unsafe { libc::kill(pid, 0) == -1 })
        && std::io::Error::last_os_error().raw_os_error() == Some(libc::ESRCH)
}

fn check_capacity(b: &Busybee) {
    // A disconnected lease disappears before pueued confirms teardown.
    b.wait_for("teardown to return held tokens", |s| {
        s.leases.is_empty() && s.held == 0
    });
    b.assert_pool_idle(POOL);
    let probe = b.run_timed(&[
        "--class",
        "none",
        "--",
        "sh",
        "-c",
        r#"echo "$$ $BUSYBEE_CLASS $BUSYBEE_CORES""#,
    ]);
    assert!(probe.status.success(), "{}", stderr(&probe));
    let out = stdout(&probe);
    let (pid, grant) = out.trim().split_once(' ').unwrap();
    assert_eq!(grant, "none 6");
    assert!(gone(pid.parse().unwrap()), "exclusive probe survived");
    b.assert_pool_idle(POOL);
    // Catch a duplicate return even if the periodic accounting tick repaired it.
    let log = fs::read_to_string(b.state_dir().join("bzbd.log")).unwrap();
    assert!(!log.contains("pool held excess tokens"), "{log}");
}

fn cancel(b: &Busybee, id: u64) {
    let out = b.run_timed(&["cancel", &id.to_string()]);
    assert!(out.status.success(), "{}", stderr(&out));
}

#[test]
#[serial_test::serial]
fn queued_shared_cancel_and_sigkill_never_start_the_child() {
    for sigkill in [false, true] {
        let Some(b) = Busybee::start_on(CONFIG) else {
            return;
        };
        let blocker = Task::shell(&b, "blocker", EXCLUSIVE, "");
        blocker.started(&b);
        let pid = blocker.read("pid").parse().unwrap();
        let marker = b.tmp.path().join("forbidden");
        let args = ["touch", marker.to_str().unwrap()];
        if sigkill {
            let mut waiting = Task::spawn(&b, "waiting", FALLBACK, "", &args);
            queued(&b, "waiting");
            waiting.kill_client();
        } else {
            // A detached lease survives its client, so only cancel can remove it.
            let out = b.run_timed(&[
                "--name",
                "waiting",
                "--detach",
                "--fallback",
                "shared",
                "--",
                args[0],
                args[1],
            ]);
            assert!(out.status.success(), "{}", stderr(&out));
            cancel(&b, queued(&b, "waiting"));
        }
        b.wait_for_leases(1);
        let s = b.status_json();
        running(&s, "blocker", "none", POOL.into());
        assert_eq!(s["held"], POOL);
        blocker.release();
        blocker.finish();
        assert!(gone(pid));
        check_capacity(&b);
        assert!(!marker.exists());
    }
}

#[test]
#[serial_test::serial]
fn running_cancel_and_sigkill_reap_shared_and_token_holding_tasks() {
    for flags in [FALLBACK, STATIC] {
        for sigkill in [false, true] {
            let Some(b) = Busybee::start_on(CONFIG) else {
                return;
            };
            let mut task = Task::shell(&b, "running", flags, "");
            task.started(&b);
            let pid = task.read("pid").parse().unwrap();
            // pueued places the command and its descendants in a process group.
            let group = unsafe { libc::getpgid(pid) };
            assert!(group > 0);
            let s = b.status_json();
            let held = if flags == STATIC { 2 } else { 0 };
            assert_eq!(s["held"], held);
            assert_eq!(s["free"], POOL - held);
            let class = if flags == STATIC { "static" } else { "shared" };
            running(&s, "running", class, held.into());
            if sigkill {
                task.kill_client();
            } else {
                cancel(&b, row(&s, "running")["id"].as_u64().unwrap());
                assert_eq!(task.wait().code(), Some(130));
            }
            // Keep the gate closed. A lost client must cause actual termination.
            b.wait_for("the task group to disappear", |_| gone(-group));
            assert!(gone(pid));
            check_capacity(&b);
            assert!(!task.dir.join("end").exists());
        }
    }
}

#[test]
#[serial_test::serial]
fn shared_failure_mirrors_the_child_exit_code() {
    let Some(b) = Busybee::start_on(CONFIG) else {
        return;
    };
    let out = b.run_timed(&[
        "--fallback",
        "shared",
        "--",
        "sh",
        "-c",
        r#"echo "$$ $BUSYBEE_CLASS $BUSYBEE_CORES"; exit 37"#,
    ]);
    assert_eq!(out.status.code(), Some(37), "{}", stderr(&out));
    let line = stdout(&out);
    let (pid, grant) = line.trim().split_once(' ').unwrap();
    assert_eq!(grant, "shared 0");
    assert!(gone(pid.parse().unwrap()));
    check_capacity(&b);
}

#[test]
#[serial_test::serial]
fn refused_nested_exclusive_leaves_the_shared_parent_running() {
    let Some(b) = Busybee::start_on(CONFIG) else {
        return;
    };
    let marker = b.tmp.path().join("forbidden");
    let out = b.run_timed(&[
        "--fallback",
        "shared",
        "--",
        "sh",
        "-c",
        r#"
        if "$1" --class none -- touch "$2"; then exit 1; fi
        echo "continued $$ $BUSYBEE_CLASS $BUSYBEE_CORES $BUSYBEE_LEASE"
    "#,
        "parent",
        env!("CARGO_BIN_EXE_busybee"),
        marker.to_str().unwrap(),
    ]);
    assert!(out.status.success(), "{}", stderr(&out));
    let log = stdout(&out);
    let fields: Vec<_> = log.lines().last().unwrap().split_whitespace().collect();
    assert_eq!(fields[0], "continued", "{log}");
    assert!(gone(fields[1].parse().unwrap()));
    assert_eq!(&fields[2..4], &["shared", "0"]);
    assert!(
        log.contains(&format!(
            "cannot run a none command under shared lease {}",
            fields[4]
        )),
        "{log}"
    );
    assert!(
        log.contains("--class shared") && !log.contains("queued"),
        "{log}"
    );
    check_capacity(&b);
    assert!(!marker.exists());
}

#[test]
#[serial_test::serial]
fn without_fallback_overrides_static_grants_and_unknown_isolation_hold() {
    use std::os::unix::fs::PermissionsExt;

    let config = format!(
        "{CONFIG}[overrides]\ncargo = {{ class = \"shared\", env = {{ MODE = \"quick\" }} }}\n"
    );
    let Some(b) = Busybee::start_on(&config) else {
        return;
    };
    let stub = |tool: &str, variable: &str| {
        let dir = b.tmp.path().join(tool);
        fs::create_dir(&dir).unwrap();
        let path = dir.join(tool);
        fs::write(
            &path,
            format!("#!/bin/sh\necho \"${variable}\" > injected\n. ./task\n"),
        )
        .unwrap();
        fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
        Task::spawn(&b, tool, &[], "", &[&format!("./{tool}")])
    };
    let check = stub("cargo", "MODE");
    check.started(&b);
    assert_eq!(check.read("grant"), "shared 0");
    assert_eq!(check.read("injected"), "quick");
    let go = stub("go", "GOMAXPROCS");
    go.started(&b);
    // The configured shared lease counts toward the static fair share.
    assert_eq!(go.read("grant"), "static 3");
    assert_eq!(go.read("injected"), "3");
    let unknown = Task::shell(&b, "unknown", &[], "cargo go");
    queued(&b, "unknown");
    let s = b.status_json();
    running(&s, "cargo", "shared", 0.into());
    running(&s, "go", "static", 3.into());
    assert_eq!(s["held"], 3);
    assert_eq!(s["free"], 3);
    assert_eq!(s["approx_in_use"], 0);
    assert_eq!(row(&s, "unknown")["class"], "none");
    check.release();
    go.release();
    check.finish();
    go.finish();
    unknown.started(&b);
    assert_eq!(unknown.read("grant"), "none 6");
    running(&b.status_json(), "unknown", "none", POOL.into());
    unknown.release();
    unknown.finish();
    b.assert_pool_idle(POOL);
}

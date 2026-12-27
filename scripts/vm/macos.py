"""macOS baselines: a candidate prepared from a pinned public image, validated on a clone.

See docs/design/agent-lab.md §Build and validate templates and §macOS workers.
macOS cannot be installed unattended the way the NixOS template is, so
`template build macos` starts from the published Tart image that
infra/vm/macos/baseline.json pins by digest: macOS with an account that has
passwordless sudo and SSH, whose password its publisher documents. The build
uses that password once, to authorize the run's own key, and then provisions
the candidate from infra/vm/macos without a person: the pinned Command Line
Tools and Nix, a neutral host name, the run's SSH host key, no password login,
warmed dependencies and GNU timeout from the development shell.

SSH is the only control channel. Apple allows two running macOS guests per
host; Tart names that refusal when a third is started.
"""
import json
import os
import re
import shlex
import socket
import subprocess
import time

import contracts
import guest
import registry
import template

CAPABILITIES = ("boot", "host_isolation", "nix_store", "dev_tools", "closed_logins", "command_access",
                "file_roundtrip", "terminal_transport", "console_capture", "task_state", "shutdown", "clean_reset")
INFRA = template.INFRA / "macos"
# Tools every routine run relies on, and what their absence means.
DEV_TOOLS = (("xcode-select -p", "the Command Line Tools are not installed"),
             ("xcrun --find clang", "the Command Line Tools have no clang"),
             ("git --version", "git is only Apple's install shim"),
             ("timeout --version", "GNU timeout, which bounds every exec, is not on PATH"))
NIX_READY = "mount | grep -q ' on /nix ' && nix --version && nix store info --store daemon"
NIX_POLL_S = 2


def checkout(user):
    return f"/Users/{user}/busybee"


def wait_for_nix(g, until, bound, sleep=time.sleep):
    """Whether the Nix store came up before `until` (monotonic). SSH answers
    before /nix is mounted, and nix runs before its daemon takes connections,
    so neither alone is readiness."""
    while True:
        if g.run(NIX_READY, bound(), check=False)[0] == 0:
            return True
        if time.monotonic() >= until:
            return False
        sleep(NIX_POLL_S)


def authorize(ip, user, password, public_key, known_hosts, timeout):
    """Add the run's key to a fresh clone of the public image, with the
    password the image is published with. ssh takes a password only from a
    terminal or an askpass program; this one answers from its environment."""
    askpass = known_hosts.with_name("askpass")
    askpass.write_text('#!/bin/sh\nprintf "%s\\n" "$BUSYBEE_LAB_IMAGE_PASSWORD"\n')
    askpass.chmod(0o700)
    env = {**os.environ, "SSH_ASKPASS": str(askpass), "SSH_ASKPASS_REQUIRE": "force",
           "BUSYBEE_LAB_IMAGE_PASSWORD": password}
    argv = ["ssh", "-F", "/dev/null", "-o", "PubkeyAuthentication=no", "-o", "PreferredAuthentications=password",
            "-o", "NumberOfPasswordPrompts=1", "-o", f"UserKnownHostsFile={known_hosts}",
            "-o", "StrictHostKeyChecking=accept-new", "-o", f"ConnectTimeout={guest.SSH_CONNECT_S}", f"{user}@{ip}",
            "umask 077 && mkdir -p .ssh && cat > .ssh/authorized_keys"]
    try:
        done = subprocess.run(argv, input=public_key.encode(), capture_output=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired as err:
        raise guest.GuestError("authorizing the run's key timed out") from err
    finally:
        askpass.unlink()
    if done.returncode != 0:
        raise guest.GuestError(f"the image's documented login was refused: {done.stderr.decode(errors='replace')[-300:]}")


def open_logins(g, timeout):
    """Ways into a guest other than its key: SSH methods beside `publickey`, and
    Screen Sharing, which the image is published with. Asked from the host,
    without the user's configuration: a connection it shares would be let in."""
    argv = ["ssh", "-F", "/dev/null", "-o", "BatchMode=yes", "-o", "PreferredAuthentications=none", "-o", "IdentityAgent=none",
            "-o", f"UserKnownHostsFile={g.known_hosts}", "-o", "StrictHostKeyChecking=yes",
            "-o", f"ConnectTimeout={guest.SSH_CONNECT_S}", f"{g.user}@{g.ip}", "true"]
    done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    offered = re.search(r"Permission denied \(([^)]*)\)", done.stderr)
    if done.returncode == 0 or not offered:
        raise RuntimeError(f"SSH did not say how it can be entered: {done.stderr.strip()[-300:] or 'it let us in'}")
    ways = [f"ssh {method}" for method in offered[1].split(",") if method != "publickey"]
    try:
        socket.create_connection((g.ip, 5900), timeout=guest.SSH_CONNECT_S).close()
        ways.append("screen sharing")
    except OSError:
        pass
    return ways


class MacLab(template.Lab):
    OS = "macos"
    CAPABILITIES = CAPABILITIES
    TTY = "/dev/ttys"
    SHUTDOWN = "sudo -n shutdown -h now"
    # As on Linux; Tart mounts every directory a VM shares with its host here.
    HOST_DEVICES = ("system_profiler SPAudioDataType | grep -q 'Input Channels' && echo microphone; "
                    "[ -e '/Volumes/My Shared Files' ] && echo shared-directory; true")

    sleep = staticmethod(time.sleep)
    authorize = staticmethod(authorize)
    open_logins = staticmethod(open_logins)

    def _user(self, cdir):
        return json.loads((cdir / "candidate.json").read_text())["guest_user"]

    # Hooks

    def _access(self, ip, cdir, known_hosts):
        known_hosts.write_text(f"{ip} {' '.join((cdir / 'host.pub').read_text().split()[:2])}\n")
        return self.open_guest(ip, cdir / "access", known_hosts, user=self._user(cdir), posix=True)

    def _prerequisites(self, g, passed):
        if not wait_for_nix(g, self._until(self.config["deadlines"]["command"]), lambda: self._bound("command"),
                            self.sleep):
            raise RuntimeError("the Nix store is not mounted at /nix, or its daemon does not answer: an "
                               "encrypted store waits for a password at boot")
        passed("nix_store", nix=g.run("nix --version", self._bound("command"))[1].strip())
        missing = [why for command, why in DEV_TOOLS if g.run(command, self._bound("command"), check=False)[0] != 0]
        if missing:
            raise RuntimeError("missing prerequisites: " + "; ".join(missing))
        passed("dev_tools", **{command.split()[0]: "present" for command, _ in DEV_TOOLS})
        ways = self.open_logins(g, self._bound("command"))
        if ways:
            raise RuntimeError(f"the guest can be entered without its key: {', '.join(ways)}")
        passed("closed_logins")

    def _identity(self, g):
        return {"macos": g.run("sw_vers -productVersion", self._bound("command"))[1].strip()}

    # Building a candidate

    def build(self, name, arch):
        op = "template build"
        pin = json.loads((self.repo / INFRA / "baseline.json").read_text())
        if arch != pin["arch"]:
            return contracts.result(op, "unsupported", f"no {name} baseline for {arch}", [
                contracts.finding("arch_unsupported", f"{name} baselines are pinned for {pin['arch']} only")])
        user = pin["user"]
        run_id = contracts.new_run_id()
        vm = f"{registry.PREFIX}tpl-{name}-{run_id}"
        cdir = template.candidate_dir(self.state, name, run_id)
        cdir.mkdir(parents=True)
        record = {"run_id": run_id, "vm": vm, "status": "building", "arch": arch, "guest_user": user}
        template._write_json(cdir / "candidate.json", record)
        expires = self._start()
        try:
            for key in ("access", "host"):
                subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"busybee-lab-{key}",
                                "-f", str(cdir / key)], check=True)
            self.reg.claim(vm, "candidate", name, run_id, expires)
            # The first build downloads the image; Tart keeps it for the next.
            self.tart.clone_image(pin["image"], vm, self._remaining())
            budget = self.config["budget"]
            self.tart.allocate(vm, budget["cpus"], budget["memory_mib"])
            self.tart.start(vm)

            ip = self.lease(vm, self._until(self.config["deadlines"]["command"]))
            guest.wait_for_port(ip, 22, self._until(self.config["deadlines"]["command"]))
            self.authorize(ip, user, pin["password"], (cdir / "access.pub").read_text(),
                           cdir / "image_known_hosts", self._bound("command"))
            stock = self.open_guest(ip, cdir / "access", cdir / "image_known_hosts", user=user, posix=True)
            stock.wait(self._until(self.config["deadlines"]["command"]))
            self._provision(stock, cdir, pin)

            g = self._access(ip, cdir, cdir / "known_hosts")
            g.wait(self._until(self.config["deadlines"]["command"]))
            tools = self._warm_and_clean(g, user)
            tools["command_line_tools"] = pin["command_line_tools"]
            problems = template.task_state_problems(self._facts(g), (cdir / "access.pub").read_text())
            if problems:
                raise RuntimeError("baseline would carry task state: " + "; ".join(problems))
            guest_arch = g.run("uname -m", self._bound("command"))[1].strip()
            self._halt(vm, g)
            image_id = self.tart.fingerprint(vm)
        except Exception as err:  # every failure ends in owned cleanup and a recorded result
            notes = self._dispose(vm, cdir / "failure-console.png")
            record.update(status="failed", reason=str(err), cleanup=notes)
            template._write_json(cdir / "candidate.json", record)
            status = "timeout" if isinstance(err, template.DeadlineExceeded) else "environment_failure"
            return contracts.result(op, status, f"candidate {run_id} failed", [
                contracts.finding(getattr(err, "code", "template_build_failed"), str(err)),
                *(contracts.finding("cleanup_incomplete", n) for n in notes)], {"candidate": run_id})

        revision, hashes = self._provenance(pin)
        record.update(status="built", manifest={
            "schema": contracts.TEMPLATE_SCHEMA, "name": name, "candidate": run_id, "os": "macos",
            "arch": guest_arch, "image": vm, "image_id": image_id,
            "provisioning_revision": revision, "lock_hashes": hashes, "tools": tools,
            "tart_version": self.tart.version(), "validated_at": None})
        template._write_json(cdir / "candidate.json", record)
        return contracts.result(op, "success", f"candidate {run_id} built; validate it next",
                                data={"candidate": run_id, "vm": vm, "image_id": image_id,
                                      "provenance": {"revision": revision, "lock_hashes": hashes, "tools": tools}})

    def _provenance(self, pin):
        revision, hashes = super()._provenance({"sha256": pin["image"].partition("@sha256:")[2]})
        hashes["image"] = hashes.pop("installer")
        hashes["nix"] = f"sha256:{pin['nix']['sha256']}"
        hashes["command_line_tools"] = pin["command_line_tools"]
        return revision, hashes

    def _provision(self, g, cdir, pin):
        """The pinned tools and the run's host key."""
        stage = "/private/tmp/busybee-lab-provision"
        g.run(f"rm -rf {stage} && mkdir -m 700 {stage} && umask 077 && cat > {stage}/hostkey", self._bound("command"),
              stdin=(cdir / "host").read_bytes())
        args = " ".join(map(shlex.quote, (pin["command_line_tools"], pin["hostname"], f"{stage}/hostkey",
                                          pin["nix"]["url"], pin["nix"]["sha256"])))
        _, out, err = g.run(f"bash -s -- {args}", self._bound("scenario"),
                            stdin=(self.repo / INFRA / "provision.sh").read_bytes())
        (cdir / "provision.log").write_text(out + err)

    def _warm_and_clean(self, g, user):
        co = checkout(user)
        source = subprocess.run(["git", "-C", str(self.repo), "archive", "HEAD"], capture_output=True,
                                check=True).stdout
        g.run(f"rm -rf {co} && mkdir -p {co} && tar -C {co} -xf -", self._bound("command"), stdin=source)
        # The dev shell and the crate sources; neither busybee nor pueued starts.
        g.run(f"cd {co} && nix develop -c cargo fetch", self._bound("scenario"))
        # Every exec is bounded by GNU timeout: take the dev shell's coreutils,
        # so its version is pinned by the repository's flake.lock.
        found = g.run(f"cd {co} && nix develop -c sh -c 'command -v timeout'", self._bound("command"))[1]
        coreutils = found.strip().splitlines()[-1].rsplit("/bin/", 1)[0]
        if not coreutils.startswith("/nix/store/"):
            raise RuntimeError(f"the dev shell's timeout is not from the Nix store: {found.strip()!r}")
        g.run(f"nix profile add {shlex.quote(coreutils)}", self._bound("command"))
        tools = {}
        for tool, command in (("macos", "sw_vers -productVersion"), ("nix", "nix --version"),
                              ("kernel", "uname -r"), ("timeout", "timeout --version | head -n 1"),
                              ("rustc", f"cd {co} && nix develop -c rustc --version")):
            tools[tool] = g.run(command, self._bound("command"))[1].strip().splitlines()[-1]
        g.run("bash -s", self._bound("command"), stdin=(self.repo / INFRA / "clean.sh").read_bytes())
        return tools

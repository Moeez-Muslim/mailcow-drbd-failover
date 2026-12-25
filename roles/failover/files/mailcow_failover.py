#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Runs mailcow on the node that currently holds the replicated disk.

DRBD and drbd-reactor decide which node that is. This program does the rest:

* holds the cluster's IP address and starts, watches and stops the mail stack
* maps mailcow's Docker volumes onto the replicated disk
* keeps the standby's container images identical to the active node's
* reports whether a failover would work right now

It is installed as /usr/local/sbin/mailcow-failover and only needs the Python
standard library.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import enum
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
import re
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any, NoReturn

__version__ = "0.1.0"

CONFIG_FILE = Path("/etc/mailcow-failover/config.toml")
SSH_KEY = Path("/etc/mailcow-failover/id_ed25519")
KNOWN_HOSTS = Path("/etc/mailcow-failover/known_hosts")
BOOT_DIR = Path("/boot")
PEER_USER = "mailcow-failover"
# What one node may ask of the other. The sudo rules list the same commands.
PEER_VERBS = ("report", "images", "load-images", "drop-old-images")

# Gone after a reboot, which is what we want for all of these.
RUN_DIR = Path("/run/mailcow-failover")
MAINTENANCE_FILE = RUN_DIR / "maintenance"
STACK_FILE = RUN_DIR / "stack.json"
ADDRESS_FILE = RUN_DIR / "addresses"

# Node-local, survives reboots.
DISPLACED_DIR = Path("/var/lib/mailcow-failover/displaced")

# Taken out of the environment, because systemd rejects messages that Docker's or
# anyone else's processes send in our name.
NOTIFY_SOCKET = os.environ.pop("NOTIFY_SOCKET", "")

# These have data to write before they stop. They get all the time mailcow allows.
STATEFUL_SERVICES = frozenset(
    ("mysql-mailcow", "redis-mailcow", "postfix-mailcow", "dovecot-mailcow", "rspamd-mailcow")
)

# mailcow scripts that stop containers on purpose.
MAILCOW_SCRIPTS = ("update.sh", "backup_and_restore.sh", "create_cold_standby.sh")


class FailoverError(Exception):
    """Something the operator should read, shown without a traceback."""


# --- configuration ----------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Config:
    resource: str
    mountpoint: Path
    project_dir: Path
    project_name: str
    vip_interface: str
    vip_addresses: tuple[str, ...]
    peer_name: str
    peer_address: str
    critical_services: tuple[str, ...] = (
        "postfix-mailcow",
        "dovecot-mailcow",
        "mysql-mailcow",
        "redis-mailcow",
        "nginx-mailcow",
        "php-fpm-mailcow",
        # Without its spam filter Postfix turns every message away for later.
        "rspamd-mailcow",
    )
    peer_ssh_port: int = 22
    # All times are in seconds.
    check_interval: int = 10
    probe_interval: int = 60
    repair_after: int = 30
    failover_after: int = 120
    start_timeout: int = 600
    stop_timeout: int = 90
    # Should always answer from both nodes, such as the gateway. Empty to disable.
    ping_address: str = ""
    max_failovers: int = 2
    failover_window: int = 3600
    notify_command: str = ""

    @classmethod
    def load(cls, path: Path = CONFIG_FILE) -> Config:
        try:
            raw = tomllib.loads(path.read_text())
        except FileNotFoundError:
            raise FailoverError(f"{path} does not exist") from None
        except tomllib.TOMLDecodeError as error:
            raise FailoverError(f"{path}: {error}") from None
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Config:
        fields = {field.name: field for field in dataclasses.fields(cls)}
        unknown = sorted(set(raw) - set(fields))
        if unknown:
            raise FailoverError(f"unknown settings: {', '.join(unknown)}")
        missing = [
            name
            for name, field in fields.items()
            if field.default is dataclasses.MISSING and name not in raw
        ]
        if missing:
            raise FailoverError(f"missing settings: {', '.join(missing)}")
        values = dict(raw)
        for name in ("mountpoint", "project_dir"):
            values[name] = Path(values[name])
        for name in ("vip_addresses", "critical_services"):
            if name in values:
                values[name] = tuple(values[name])
        # Written the way `ip` prints them.
        values["vip_addresses"] = tuple(
            str(ipaddress.ip_interface(address)) for address in values["vip_addresses"]
        )
        return cls(**values)

    @property
    def volume_root(self) -> Path:
        return self.mountpoint / "volumes"

    @property
    def failover_log(self) -> Path:
        # On the replicated disk, so both nodes count the same failovers.
        return self.mountpoint / ".mailcow-failover" / "failovers.json"


# --- running commands -------------------------------------------------------


def log(message: str, level: int = 6) -> None:
    """Print for the journal. Levels follow syslog: 3 error, 4 warning, 6 info."""
    prefix = f"<{level}>" if os.environ.get("JOURNAL_STREAM") else ""
    print(f"{prefix}{message}", flush=True)


def run(
    argv: Sequence[str],
    *,
    timeout: float = 30,
    cwd: Path | None = None,
    stdin: Any = subprocess.DEVNULL,
) -> str:
    """Run a command and return its output, or raise a readable error."""
    env = None
    if cwd is not None:
        # Compose records the directory it runs in and recreates every container
        # when it changes. PWD keeps the path as typed, symlinks included, so
        # this tool and an admin in the same directory look the same to it.
        env = {**os.environ, "PWD": str(cwd)}
    name = shlex.join(argv[:3])
    try:
        done = subprocess.run(
            argv,
            timeout=timeout,
            cwd=cwd,
            env=env,
            stdin=stdin,
            capture_output=True,
            text=True,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise FailoverError(f"'{name}' did not finish within {timeout:.0f}s") from None
    except OSError as error:
        raise FailoverError(f"'{name}' could not run: {error}") from None
    if done.returncode != 0:
        reason = (done.stderr or done.stdout).strip().splitlines()
        detail = reason[-1] if reason else f"exit code {done.returncode}"
        raise FailoverError(f"'{name}' failed: {detail}")
    return done.stdout


def compose(cfg: Config, *args: str, timeout: float = 60) -> str:
    return run(["docker", "compose", *args], timeout=timeout, cwd=cfg.project_dir)


def sd_notify(message: str) -> None:
    """Tell systemd about readiness and status."""
    if not NOTIFY_SOCKET:
        return
    address = NOTIFY_SOCKET.replace("@", "\0", 1) if NOTIFY_SOCKET[0] == "@" else NOTIFY_SOCKET
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.sendto(message.encode(), address)


RELOAD = threading.Event()


def pause(seconds: float) -> None:
    """Sleep. After `systemctl reload`, continue as the installed version of this
    program with the current config. The mail stack does not notice."""
    if RELOAD.wait(seconds):
        os.environ["NOTIFY_SOCKET"] = NOTIFY_SOCKET
        os.execv(sys.executable, [sys.executable, *sys.argv])


def handle_signals() -> None:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.signal(signal.SIGHUP, lambda *_: RELOAD.set())


def notify(cfg: Config, event: str, message: str) -> None:
    """Hand an event to the operator's notification command, if there is one."""
    log(message, 6 if event in ("active", "recovered") else 4)
    if not cfg.notify_command:
        return
    # In a unit of its own a slow command cannot delay a failover, and it is not
    # killed when the failover stops this service.
    try:
        run(
            [
                "systemd-run", "--quiet", "--collect", "--property=RuntimeMaxSec=60",
                # Else systemd puts the values into the command before the shell
                # reads it, and the shell would run what is in a message.
                "--expand-environment=no",
                f"--setenv=FAILOVER_EVENT={event}",
                f"--setenv=FAILOVER_NODE={os.uname().nodename}",
                f"--setenv=FAILOVER_MESSAGE={message}",
                "/bin/sh", "-c", cfg.notify_command,
            ]
        )  # fmt: skip
    except FailoverError as error:
        log(f"notify command did not start: {error}", 4)


# --- DRBD -------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Peer:
    name: str
    connected: bool
    role: str
    disk: str
    diskless: bool
    synced: float


@dataclasses.dataclass(frozen=True)
class Drbd:
    role: str
    disk: str
    quorum: bool
    peers: tuple[Peer, ...]

    @classmethod
    def parse(cls, text: str) -> Drbd:
        """Read the output of `drbdsetup status <resource> --json`."""
        resource = json.loads(text)[0]
        device = resource["devices"][0]
        peers = []
        for connection in resource["connections"]:
            remote = (connection.get("peer_devices") or [{}])[0]
            peers.append(
                Peer(
                    name=connection["name"],
                    connected=connection["connection-state"] == "Connected",
                    role=connection.get("peer-role", "Unknown"),
                    disk=remote.get("peer-disk-state", "DUnknown"),
                    diskless=bool(remote.get("peer-client", False)),
                    synced=float(remote.get("percent-in-sync", 0)),
                )
            )
        return cls(
            role=resource["role"],
            disk=device["disk-state"],
            quorum=bool(device["quorum"]),
            peers=tuple(peers),
        )

    @classmethod
    def read(cls, cfg: Config) -> Drbd:
        return cls.parse(run(["drbdsetup", "status", cfg.resource, "--json"], timeout=10))

    @property
    def active(self) -> bool:
        return self.role == "Primary"

    @property
    def roles(self) -> tuple[str, ...]:
        return (self.role, *(peer.role for peer in self.peers))

    def peer(self, name: str) -> Peer | None:
        return next((peer for peer in self.peers if peer.name == name), None)


# --- Docker volumes ---------------------------------------------------------


class VolumeStep(enum.Enum):
    KEEP = "already on the replicated disk"
    CREATE = "create on the replicated disk"
    ADOPT = "copy onto the replicated disk"
    DISPLACE = "set aside, the replicated disk already has this data"
    FOREIGN = "managed by the operator"


def plan_volume(
    spec: dict[str, Any], existing: dict[str, Any] | None, target: Path, target_has_data: bool
) -> VolumeStep:
    """Decide what one mailcow volume needs before the stack can start.

    spec comes from `docker compose config`, existing from `docker volume
    inspect` and is None when the volume does not exist on this node.
    """
    if spec.get("external") or (spec.get("driver_opts") or {}):
        return VolumeStep.FOREIGN
    if existing is None:
        return VolumeStep.CREATE
    device = (existing.get("Options") or {}).get("device")
    if device == str(target):
        return VolumeStep.KEEP
    if device:
        return VolumeStep.FOREIGN
    return VolumeStep.DISPLACE if target_has_data else VolumeStep.ADOPT


def has_data(path: Path) -> bool:
    return path.is_dir() and any(path.iterdir())


def inspect_volume(name: str) -> dict[str, Any] | None:
    try:
        volume: dict[str, Any] = json.loads(run(["docker", "volume", "inspect", name]))[0]
    except FailoverError as error:
        if "no such volume" in str(error).lower():
            return None
        raise
    return volume


def compose_model(cfg: Config) -> dict[str, Any]:
    """docker-compose.yml with all settings and overrides applied."""
    model: dict[str, Any] = json.loads(compose(cfg, "config", "--format", "json"))
    return model


def prepare_volumes(cfg: Config, model: dict[str, Any]) -> None:
    """Make every mailcow volume a directory on the replicated disk.

    The volumes are created before Compose sees them, with the labels Compose
    would set. mailcow's own files and scripts then work unchanged, and a volume
    that a mailcow update adds is replicated from its first start.
    """
    for key, spec in model.get("volumes", {}).items():
        name = spec["name"]
        target = cfg.volume_root / key
        existing = inspect_volume(name)
        step = plan_volume(spec, existing, target, has_data(target))
        if step is VolumeStep.FOREIGN:
            continue
        if step is VolumeStep.KEEP:
            target.mkdir(parents=True, exist_ok=True)
            continue
        log(f"volume {name}: {step.value}")
        if existing is not None:
            data = Path(existing["Mountpoint"])
            if step is VolumeStep.ADOPT:
                copy_into_place(data, target)
            displace_volume(name, data)
        target.mkdir(parents=True, exist_ok=True)
        run(
            [
                "docker", "volume", "create", "--driver", "local",
                "--opt", "type=none", "--opt", "o=bind", "--opt", f"device={target}",
                "--label", f"com.docker.compose.project={cfg.project_name}",
                "--label", f"com.docker.compose.volume={key}",
                name,
            ]
        )  # fmt: skip


def copy_into_place(source: Path, target: Path) -> None:
    """Copy a volume so that a half-finished copy is never mistaken for data."""
    partial = target.with_name(target.name + ".partial")
    if partial.exists():
        shutil.rmtree(partial)
    target.parent.mkdir(parents=True, exist_ok=True)
    run(["cp", "--archive", "--reflink=auto", str(source), str(partial)], timeout=6 * 3600)
    run(["sync", "--file-system", str(partial)], timeout=600)
    if target.exists():
        target.rmdir()
    partial.rename(target)


def displace_volume(name: str, data: Path) -> None:
    """Remove a node-local volume but keep its files. Mail is never deleted here."""
    if has_data(data):
        DISPLACED_DIR.mkdir(parents=True, exist_ok=True)
        keep = DISPLACED_DIR / f"{name}-{time.strftime('%Y%m%d-%H%M%S')}"
        shutil.move(data, keep)
        log(f"kept the node-local copy of {name} in {keep}", 4)
    run(["docker", "volume", "rm", name])


def unreplicated_volumes(cfg: Config) -> list[str]:
    """Volumes of the running stack that would be left behind in a failover."""
    label = f"label=com.docker.compose.project={cfg.project_name}"
    names = run(["docker", "volume", "ls", "--quiet", "--filter", label]).split()
    if not names:
        return []
    root = str(cfg.mountpoint) + "/"
    return [
        volume["Name"]
        for volume in json.loads(run(["docker", "volume", "inspect", *names]))
        if not (volume.get("Options") or {}).get("device", "").startswith(root)
    ]


# --- health of the mail stack -----------------------------------------------


@dataclasses.dataclass
class Health:
    critical: list[str] = dataclasses.field(default_factory=list)
    warnings: list[str] = dataclasses.field(default_factory=list)


def list_containers(cfg: Config) -> dict[str, dict[str, str]]:
    """Map each mailcow service to its container."""
    label = f"label=com.docker.compose.project={cfg.project_name}"
    template = (
        '{"id":{{json .ID}},"state":{{json .State}},"status":{{json .Status}},'
        '"service":{{json (.Label "com.docker.compose.service")}}}'
    )
    lines = run(
        ["docker", "ps", "--all", "--no-trunc", "--filter", label, "--format", template], timeout=20
    )
    return {item["service"]: item for item in map(json.loads, lines.splitlines())}


def judge_containers(containers: dict[str, dict[str, str]], critical: Iterable[str]) -> Health:
    health = Health()
    critical = set(critical)
    for service in sorted(critical - set(containers)):
        health.critical.append(f"{service} has no container")
    for service, container in sorted(containers.items()):
        status = container["status"].lower()
        if container["state"] != "running":
            problem = f"{service} is {container['state']}"
        elif "(unhealthy)" in status:
            problem = f"{service} is unhealthy"
        else:
            continue
        (health.critical if service in critical else health.warnings).append(problem)
    return health


def container_address(container_id: str) -> str:
    template = "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}"
    addresses = run(["docker", "inspect", "--format", template, container_id]).split()
    if not addresses:
        raise FailoverError("container has no address")
    return addresses[0]


def probe_greeting(
    address: str, port: int, expected: str, goodbye: str, timeout: float = 15
) -> None:
    """Connect like a mail client would and wait for the server's greeting."""
    try:
        with socket.create_connection((address, port), timeout=timeout) as sock:
            greeting = sock.recv(512).decode("ascii", "replace")
            with contextlib.suppress(OSError):
                sock.sendall(f"{goodbye}\r\n".encode())
    except OSError as error:
        raise FailoverError(f"no answer on port {port}: {error}") from None
    if not greeting.startswith(expected):
        raise FailoverError(f"unexpected greeting on port {port}: {greeting.strip()[:60]!r}")


def probe_port(address: str, port: int, timeout: float = 15) -> None:
    try:
        socket.create_connection((address, port), timeout=timeout).close()
    except OSError as error:
        raise FailoverError(f"no answer on port {port}: {error}") from None


def probe_login_backend(address: str, port: int = 8081, timeout: float = 15) -> None:
    """Fetch a page that needs nginx, PHP, MySQL and Redis, as every login does.

    rspamd uses the same page all the time, and it leaves nothing in the logs that
    looks like a failed login.
    """
    connection = http.client.HTTPConnection(address, port, timeout=timeout)
    try:
        connection.request("GET", "/aliasexp.php")
        status = connection.getresponse().status
    except (OSError, http.client.HTTPException) as error:
        raise FailoverError(f"the login backend does not answer: {error}") from None
    finally:
        connection.close()
    # If a later version drops the page we get a 404, which is not a fault.
    if status >= 500:
        raise FailoverError(f"the login backend answers with error {status}")


def probe_disk(cfg: Config) -> None:
    """Write through to the replicated disk. Catches one that went read-only."""
    script = 'set -e; echo ok > "$1.new"; sync "$1.new"; mv "$1.new" "$1"'
    target = cfg.failover_log.parent / "write-test"
    run(["sh", "-c", script, "sh", str(target)], timeout=20)


def outside_reachable(cfg: Config) -> bool:
    """False if this node cannot reach the address that should always answer.

    With a separate network for replication, a node can lose the network its mail
    comes in on while DRBD sees nothing wrong.
    """
    if not cfg.ping_address:
        return True
    try:
        run(
            [
                "ping", "-q", "-c", "3", "-i", "0.5", "-W", "2",
                "-I", cfg.vip_interface, cfg.ping_address,
            ]
        )  # fmt: skip
    except FailoverError:
        return False
    return True


def check_stack(cfg: Config, *, probe: bool) -> Health:
    """Look at the stack. With probe, also talk to it, which leaves log lines."""
    try:
        containers = list_containers(cfg)
    except FailoverError as error:
        return Health(critical=[f"Docker does not respond: {error}"])
    health = judge_containers(containers, cfg.critical_services)
    if not probe or health.critical:
        return health
    if not outside_reachable(cfg):
        health.critical.append(f"{cfg.ping_address} does not answer on {cfg.vip_interface}")
    try:
        probe_disk(cfg)
    except FailoverError as error:
        health.critical.append(f"replicated disk: {error}")
    probes: tuple[tuple[str, Callable[[str], None]], ...] = (
        ("postfix-mailcow", lambda address: probe_greeting(address, 25, "220", "QUIT")),
        ("dovecot-mailcow", lambda address: probe_greeting(address, 143, "* OK", "a LOGOUT")),
        ("rspamd-mailcow", lambda address: probe_port(address, 9900)),
        ("nginx-mailcow", probe_login_backend),
    )
    for service, attempt in probes:
        if service not in containers:
            continue
        try:
            attempt(container_address(containers[service]["id"]))
        except FailoverError as error:
            health.critical.append(f"{service}: {error}")
    return health


# --- deciding what to do about bad health -----------------------------------


class Action(enum.Enum):
    NOTHING = "nothing"
    REPAIR = "repair"
    FAIL_OVER = "fail over"


class Escalation:
    """Turns a run of failed checks into one action at a time.

    A failover costs a minute of downtime, so it is the last step: first Docker
    and mailcow's watchdog get a chance, then the stack is repaired in place, and
    only then does the other node take over.
    """

    def __init__(self, repair_after: float, failover_after: float) -> None:
        self.repair_after = repair_after
        self.failover_after = failover_after
        self.reset()

    def reset(self) -> None:
        self.failing_since: float | None = None
        self.next_step = 0.0

    def next_action(self, now: float, healthy: bool, can_fail_over: Callable[[], bool]) -> Action:
        if healthy:
            self.reset()
            return Action.NOTHING
        if self.failing_since is None:
            self.failing_since = now
            self.next_step = now + self.repair_after
        if now < self.next_step:
            return Action.NOTHING
        deadline = self.failing_since + self.failover_after
        if now >= deadline and can_fail_over():
            return Action.FAIL_OVER
        self.next_step = deadline if now < deadline else now + self.failover_after
        return Action.REPAIR


def recent_failovers(text: str, now: float, window: float) -> list[dict[str, Any]]:
    """Failovers caused by bad health that are still inside the window."""
    try:
        entries = json.loads(text)
    except ValueError:
        return []
    return [entry for entry in entries if now - entry.get("time", 0) < window]


def read_failovers(cfg: Config) -> list[dict[str, Any]]:
    try:
        text = cfg.failover_log.read_text()
    except OSError:
        return []
    return recent_failovers(text, time.time(), cfg.failover_window)


def record_failover(cfg: Config, reason: str) -> None:
    entries = read_failovers(cfg)
    entries.append({"time": time.time(), "from": os.uname().nodename, "reason": reason})
    try:
        cfg.failover_log.parent.mkdir(parents=True, exist_ok=True)
        cfg.failover_log.write_text(json.dumps(entries, indent=2) + "\n")
    except OSError as error:
        # The disk may be what is broken. That is no reason to stay.
        log(f"cannot write {cfg.failover_log}: {error}", 4)


def failover_would_help(cfg: Config) -> bool:
    """True if the other node is likely to do better than this one."""
    failovers = read_failovers(cfg)
    both_failed = any(entry.get("from") == cfg.peer_name for entry in failovers)
    if both_failed and len(failovers) >= cfg.max_failovers:
        log(
            f"already failed over {len(failovers)} times in the last "
            f"{cfg.failover_window // 60} minutes, and not only from here. The fault "
            "is probably not in this node, so mailcow stays.",
            3,
        )
        return False
    try:
        peer = Drbd.read(cfg).peer(cfg.peer_name)
    except FailoverError as error:
        log(f"cannot read DRBD state: {error}", 3)
        return False
    if peer is None or not peer.connected or peer.disk != "UpToDate":
        log(f"{cfg.peer_name} has no current copy of the data, staying here", 3)
        return False
    try:
        report = ask_peer(cfg, "report")
    except FailoverError as error:
        # Mail is already down here and the disk over there is good.
        log(f"cannot ask {cfg.peer_name} how it is doing, trying it anyway: {error}", 4)
        return True
    busy: list[str] = []
    with contextlib.suppress(FailoverError, ValueError):
        busy = port_conflicts(published_ports(compose_model(cfg)), report.get("listening") or [])
    obstacles = [
        f"other programs use mailcow's ports: {', '.join(busy)}" if busy else None,
        "Docker is not running" if not report.get("docker") else None,
        f"it cannot reach {cfg.ping_address}" if report.get("outside") is False else None,
        report.get("takeover_problem"),
    ]
    for obstacle in filter(None, obstacles):
        log(f"{cfg.peer_name} would not do better, staying here: {obstacle}", 3)
        return False
    return True


def evict(cfg: Config, *, wait: bool) -> None:
    """Give the resource to the other node.

    This blocks the node from being chosen again until the other one has taken
    over. Simply failing would start a race that the broken node can win.

    It runs in a unit of its own. That way it survives the service it stops, and
    an SSH session that ends because it came in over the address that moves.

    If nobody takes over, `evict` would start mailcow here again by itself. Should
    that fail too, drbd-reactor would not know. This node would keep the disk
    without running anything, and neither node would ever try again. So only lift
    the block here. drbd-reactor tries every 20 seconds and cleans up in between.
    """
    options = ["--wait"] if wait else []
    unblock = f"systemctl unmask --runtime drbd-services@{cfg.resource}.target"
    run(
        [
            "systemd-run", "--quiet", "--collect", "--unit=mailcow-failover-evict", *options,
            # Runs in any case, even if the command below is killed.
            f"--property=ExecStopPost={unblock}",
            "drbd-reactorctl", "evict", "--keep-masked", "--delay", "60", cfg.resource,
        ],
        timeout=300,
    )  # fmt: skip


def hand_over(cfg: Config, reason: str) -> None:
    record_failover(cfg, reason)
    notify(cfg, "failover", f"moving mailcow to {cfg.peer_name}: {reason}")
    evict(cfg, wait=False)


# --- maintenance ------------------------------------------------------------


def mailcow_script_running(cfg: Config, proc: Path = Path("/proc")) -> str | None:
    """Name of a mailcow script that is at work in the project directory."""
    project = os.path.realpath(cfg.project_dir)
    for entry in processes(proc):
        try:
            words = (entry / "cmdline").read_bytes().split(b"\0")
            script = next(
                (
                    name
                    for word in words[:3]
                    if (name := Path(word.decode(errors="replace")).name) in MAILCOW_SCRIPTS
                ),
                None,
            )
            if script and os.path.realpath(entry / "cwd").startswith(project):
                return script
        except OSError:
            continue
    return None


def maintenance_reason(cfg: Config) -> str | None:
    try:
        return MAINTENANCE_FILE.read_text().strip() or "requested by the operator"
    except OSError:
        script = mailcow_script_running(cfg)
        return f"{script} is running" if script else None


@contextlib.contextmanager
def maintenance(reason: str) -> Iterator[None]:
    """Pause health-based repairs and failovers. Node failures still fail over."""
    already_on = MAINTENANCE_FILE.exists()
    RUN_DIR.mkdir(exist_ok=True)
    if not already_on:
        MAINTENANCE_FILE.write_text(reason + "\n")
    try:
        yield
    finally:
        if not already_on:
            MAINTENANCE_FILE.unlink(missing_ok=True)


# --- the service that runs mailcow ------------------------------------------


def write_stack_state(
    state: str, health: Health | None = None, unreplicated: Iterable[str] = ()
) -> None:
    """Leave the monitor's view where `status` can find it."""
    RUN_DIR.mkdir(exist_ok=True)
    previous = read_stack_state()
    since = previous.get("since") if previous.get("state") == state else None
    problems = health.critical if health else []
    data = {
        "state": state,
        "since": since or time.time(),
        "critical": problems,
        "warnings": health.warnings if health else [],
        "unreplicated": list(unreplicated),
    }
    partial = STACK_FILE.with_suffix(".new")
    partial.write_text(json.dumps(data))
    partial.replace(STACK_FILE)
    sd_notify(f"STATUS={': '.join(filter(None, (state, '; '.join(problems))))}")


def read_stack_state() -> dict[str, Any]:
    try:
        state: dict[str, Any] = json.loads(STACK_FILE.read_text())
    except (OSError, ValueError):
        return {}
    return state


def preflight(cfg: Config) -> None:
    """Refuse to start on a node that cannot run the stack.

    Failing here makes drbd-reactor release the disk, so the other node can try.
    """
    if not os.path.ismount(cfg.mountpoint):
        raise FailoverError(f"{cfg.mountpoint} is not mounted")
    if not (cfg.project_dir / "mailcow.conf").exists():
        raise FailoverError(f"no mailcow installation in {cfg.project_dir}")
    run(["docker", "version", "--format", "{{.Server.Version}}"], timeout=60)
    cfg.failover_log.parent.mkdir(parents=True, exist_ok=True)


def start_stack(cfg: Config) -> None:
    RUN_DIR.mkdir(exist_ok=True)
    with (RUN_DIR / "start.lock").open("w") as lock:
        # A repair and a command from the operator may come at the same time, and
        # two runs of Compose undo each other's work.
        fcntl.flock(lock, fcntl.LOCK_EX)
        model = compose_model(cfg)
        prepare_volumes(cfg, model)
        if any(network_differs(spec) for spec in model.get("networks", {}).values()):
            # Compose would replace the network under the running containers and
            # connect them again without their fixed addresses. One of these is the
            # DNS server's, so nothing would find anything any more.
            log("the network settings have changed, stopping mailcow first")
            stop_stack(cfg)
        compose(cfg, "up", "--detach", "--remove-orphans", timeout=cfg.start_timeout)


def network_differs(spec: dict[str, Any]) -> bool:
    """True if a network exists, but not the way `docker compose config` wants it."""
    if spec.get("external"):
        return False
    try:
        actual = json.loads(run(["docker", "network", "inspect", spec["name"]]))[0]
    except FailoverError:
        return False
    ipv6 = bool(spec.get("enable_ipv6"))
    configured = (spec.get("ipam") or {}).get("config") or []
    wanted = {ipaddress.ip_network(item["subnet"]) for item in configured if "subnet" in item}
    present = {ipaddress.ip_network(item["Subnet"]) for item in actual["IPAM"]["Config"] or []}
    # Docker leaves out the IPv6 subnet of a network without IPv6.
    wanted = {subnet for subnet in wanted if ipv6 or subnet.version == 4}
    return ipv6 != actual["EnableIPv6"] or not wanted <= present


def apply_changes(cfg: Config) -> None:
    """Bring a running stack in line with its files. Clients wait meanwhile."""
    load_hold_rules(cfg)
    hold_clients(cfg)
    start_stack(cfg)
    if not wait_until_healthy(cfg, time.monotonic() + cfg.start_timeout):
        raise FailoverError("mailcow did not become healthy, see 'docker compose ps'")
    release_clients()
    report_health(cfg, check_stack(cfg, probe=False))
    deliver_waiting_mail(cfg)


def wait_until_healthy(cfg: Config, deadline: float) -> bool:
    while True:
        health = check_stack(cfg, probe=True)
        if not health.critical:
            return True
        write_stack_state("starting", health)
        if time.monotonic() >= deadline:
            return False
        time.sleep(2)


def cmd_run(cfg: Config, _args: argparse.Namespace) -> None:
    """Hold the address, start mailcow and watch both until systemd stops us.

    One service does all of it on purpose. systemd does not wait for a service
    that is cleaning up after its own failure, so with two of them the disk could
    be unmounted under the containers of one while the other restarts.
    """
    handle_signals()
    # Stopping removes the state, so if there is one, this is a reload.
    running = bool(read_stack_state())
    if not running:
        preflight(cfg)
        load_hold_rules(cfg)
        hold_clients(cfg)
    take_addresses(cfg)
    threading.Thread(target=keep_addresses, args=(cfg,), daemon=True).start()
    if running:
        log("continuing after a reload")
        monitor(cfg, was_healthy=True)
    write_stack_state("starting")
    # drbd-reactor handles no other event, such as lost quorum, until its units
    # have started. So report ready now and do the slow part afterwards.
    sd_notify("READY=1")
    mail = cfg.volume_root / "vmail-vol-1"
    threading.Thread(target=drop_dead_locks, args=(mail, time.time()), daemon=True).start()

    begun = time.monotonic()
    started = False
    try:
        start_stack(cfg)
        started = wait_until_healthy(cfg, begun + cfg.start_timeout)
        if started:
            release_clients()
            report_health(cfg, check_stack(cfg, probe=False))
            took = time.monotonic() - begun
            notify(cfg, "active", f"mailcow is up on {os.uname().nodename} after {took:.0f}s")
            deliver_waiting_mail(cfg)
            run(["systemctl", "start", "--no-block", "mailcow-failover-images.service"])
    except (FailoverError, OSError) as error:
        log(f"starting mailcow: {error}", 3)
    monitor(cfg, started)


def deliver_waiting_mail(cfg: Config) -> None:
    """Deliver what had been accepted but not delivered when Postfix stopped.

    mailcow runs a second queue manager for its watchdog, on the same queue. When
    both start and find messages there, they get in each other's way, and some of
    the messages then wait for up to five minutes.
    """
    try:
        compose(cfg, "exec", "--no-TTY", "postfix-mailcow", "postqueue", "-f")
    except FailoverError as error:
        log(f"mail in the queue may have to wait some minutes: {error}", 4)


def report_health(cfg: Config, health: Health) -> None:
    if health.critical:
        write_stack_state("unhealthy", health)
    else:
        write_stack_state("healthy", health, unreplicated_volumes(cfg))


def monitor(cfg: Config, was_healthy: bool) -> NoReturn:
    escalation = Escalation(cfg.repair_after, cfg.failover_after)
    last_probe = 0.0
    while True:
        pause(cfg.check_interval)
        try:
            reason = maintenance_reason(cfg)
            if reason:
                escalation.reset()
                write_stack_state(f"maintenance ({reason})")
                was_healthy = True
                continue
            now = time.monotonic()
            # Talk to the services once a minute, and every time while in doubt.
            probe = not was_healthy or now - last_probe >= cfg.probe_interval
            health = check_stack(cfg, probe=probe)
            if probe:
                last_probe = now
            healthy = not health.critical
            report_health(cfg, health)
            if healthy != was_healthy:
                was_healthy = healthy
                if healthy:
                    notify(cfg, "recovered", "mailcow is healthy again")
                    deliver_waiting_mail(cfg)
                else:
                    notify(cfg, "degraded", f"mailcow is unhealthy: {'; '.join(health.critical)}")
            action = escalation.next_action(now, healthy, lambda: failover_would_help(cfg))
            if action is Action.REPAIR:
                log("repairing the stack in place", 4)
                start_stack(cfg)
            elif action is Action.FAIL_OVER:
                hand_over(cfg, "; ".join(health.critical))
                escalation.reset()
        except Exception as error:
            # Whatever goes wrong in here, ending would stop a mail server that
            # may be working fine.
            log(f"while checking on mailcow: {error or repr(error)}", 3)


def cmd_teardown(cfg: Config, _args: argparse.Namespace) -> None:
    """Stop mailcow and make sure nothing keeps the replicated disk busy.

    systemd runs this after the service has ended for any reason. If the disk
    stays busy, DRBD cannot demote and the node reboots, so try hard.
    """
    STACK_FILE.unlink(missing_ok=True)
    try:
        hold_clients(cfg)
        for description, attempt in (
            ("stopping mailcow", stop_stack),
            ("removing the containers by force", remove_containers),
            ("killing the containers without Docker's help", kill_containers),
        ):
            log(description)
            try:
                attempt(cfg)
            except FailoverError as error:
                log(f"{description} failed: {error}", 4)
            if not container_cgroups_using(cfg):
                break
        end_processes_using(cfg)
    finally:
        give_up_addresses(cfg)
        drop_hold_rules()


def stop_stack(cfg: Config) -> None:
    """Stop everything, but do not wait for containers that have nothing to save.

    A few of them ignore the request to stop until Docker kills them, which takes
    up to 30 seconds and would make up most of a switchover.
    """
    containers = list_containers(cfg)
    if containers:
        # New clients are held back by now. Let logins that are under way finish,
        # the containers that check passwords are among the first to stop.
        time.sleep(1)
    stateless = [
        container["id"]
        for service, container in containers.items()
        if service not in STATEFUL_SERVICES
    ]
    if stateless:
        run(["docker", "stop", "-t", "3", *stateless], timeout=30)
    compose(cfg, "down", timeout=cfg.stop_timeout)


def remove_containers(cfg: Config) -> None:
    label = f"label=com.docker.compose.project={cfg.project_name}"
    ids = run(["docker", "ps", "--all", "--quiet", "--filter", label], timeout=15).split()
    if ids:
        run(["docker", "rm", "--force", *ids], timeout=30)


def processes(proc: Path = Path("/proc")) -> Iterator[Path]:
    return (entry for entry in proc.iterdir() if entry.name.isdigit())


def container_cgroups_using(cfg: Config) -> set[Path]:
    """Container cgroups that still have the replicated disk mounted.

    Containers can outlive the Docker daemon, so this asks the kernel instead.
    """
    if not os.path.ismount(cfg.mountpoint):
        return set()
    device = cfg.mountpoint.stat().st_dev
    needle = f" {os.major(device)}:{os.minor(device)} "
    found = set()
    for process in processes():
        with contextlib.suppress(OSError):
            cgroup = (process / "cgroup").read_text().strip().rpartition("::")[2]
            if "docker-" in cgroup and needle in (process / "mountinfo").read_text():
                found.add(Path("/sys/fs/cgroup") / cgroup.lstrip("/"))
    return found


def kill_containers(cfg: Config) -> None:
    for cgroup in container_cgroups_using(cfg):
        with contextlib.suppress(OSError):
            (cgroup / "cgroup.kill").write_text("1")
    time.sleep(2)


def processes_using(cfg: Config) -> dict[int, str]:
    """Processes outside of containers that keep the replicated disk busy.

    A shell whose current directory is on the disk is enough for that.
    """
    if not os.path.ismount(cfg.mountpoint):
        return {}
    device = cfg.mountpoint.stat().st_dev

    def uses_disk(process: Path) -> bool:
        for link in (
            process / "cwd",
            process / "root",
            process / "exe",
            *(process / "fd").iterdir(),
        ):
            with contextlib.suppress(OSError):
                if link.stat().st_dev == device:
                    return True
        return False

    found = {}
    for process in processes():
        # Processes come and go while we look.
        with contextlib.suppress(OSError):
            if "docker-" not in (process / "cgroup").read_text() and uses_disk(process):
                found[int(process.name)] = (process / "comm").read_text().strip()
    found.pop(os.getpid(), None)
    return found


def end_processes_using(cfg: Config) -> None:
    for number in (signal.SIGTERM, signal.SIGKILL):
        left = processes_using(cfg)
        if not left:
            return
        log(f"ending what still uses {cfg.mountpoint}: {describe_processes(left)}", 4)
        for pid in left:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, number)
        time.sleep(1)


def describe_processes(found: dict[int, str]) -> str:
    return ", ".join(f"{name} (pid {pid})" for pid, name in found.items())


def cmd_boot(cfg: Config, _args: argparse.Namespace) -> None:
    """Remove containers left over from a crash, before the cluster starts.

    mailcow's containers restart with Docker. On a node that crashed while
    active, that would bring back half a mail server without its data.
    """
    if os.path.ismount(cfg.mountpoint):
        raise FailoverError(f"{cfg.mountpoint} is mounted, not touching any containers")
    remove_containers(cfg)


# --- locks that a crash leaves behind ---------------------------------------

DOVECOT_LOCK = "dovecot-uidlist.lock"


def drop_dead_locks(mail: Path, started: float) -> None:
    """Delete Dovecot's locks from before this start. Nobody holds them any more.

    Dovecot locks a mailbox with a file while it delivers to it, and a crash
    leaves that file behind. It names a process and a host. On the same host
    Dovecot sees that the process is gone, but here the host is a container that
    no longer exists. So it waits two minutes to be sure, and until then a mailbox
    with new messages does not open.
    """
    # After two minutes Dovecot replaces dead locks itself. Stop before that, or
    # we might delete the new one.
    deadline = time.monotonic() + 100
    for directory, children, files in os.walk(mail):
        if time.monotonic() > deadline:
            return
        # These hold the messages, which can be millions of files, but no locks.
        children[:] = [name for name in children if name not in ("cur", "new", "tmp")]
        if DOVECOT_LOCK in files:
            lock = Path(directory) / DOVECOT_LOCK
            with contextlib.suppress(OSError):
                if lock.stat().st_mtime < started:
                    lock.unlink()
                    log(f"deleted a lock from before the failover: {lock}")


# --- letting clients wait while mailcow starts or stops ---------------------
#
# Dovecot and Postfix answer before they can check a password, and for a moment
# after they no longer can. Clients that connect in between are told that their
# login failed. Many then ask the user for a new password, and Dovecot slows down
# everyone who shares their address.
#
# When a request for a connection is dropped instead, the client's system repeats
# it by itself a moment later. By then this node is ready, or the other one has
# the address. Connections that exist already are not affected.
#
# The addresses in the rule expire, so nothing that goes wrong here can keep the
# ports closed for long.

HOLD_TABLE = "inet mailcow-failover"
HOLD_SECONDS = 60


def published_ports(model: dict[str, Any]) -> list[tuple[str, str]]:
    """Address and port of all that mailcow listens on, as set in mailcow.conf."""
    return sorted(
        {
            (port.get("host_ip") or "", str(port["published"]))
            for service in model["services"].values()
            for port in service.get("ports") or []
            if port.get("published")
        }
    )


def client_ports(model: dict[str, Any]) -> list[str]:
    """The ports that can be reached from outside."""
    ports = published_ports(model)
    return sorted({port for address, port in ports if not address.startswith("127.")})


def hold_rules(cfg: Config, ports: Sequence[str]) -> str:
    """Rules that drop requests for new connections to the addresses in a set."""
    lines = [f"table {HOLD_TABLE} {{"]
    for version, family in (4, "ip"), (6, "ip6"):
        lines += [
            f"set held{version} {{ type ipv{version}_addr; flags timeout; }}",
            f"chain hold{version} {{",
            "type filter hook prerouting priority raw; policy accept;",
            f'iifname "{cfg.vip_interface}" {family} daddr @held{version} '
            f"tcp dport {{ {', '.join(ports)} }} tcp flags & (syn | ack) == syn drop",
            "}",
        ]
    return "\n".join([*lines, "}"])


def load_hold_rules(cfg: Config) -> None:
    """Load the rules for the ports that mailcow uses now. They hold nobody yet."""
    try:
        drop_hold_rules()
        run(["nft", hold_rules(cfg, client_ports(compose_model(cfg)))])
    except FailoverError as error:
        log(f"cannot make clients wait while mailcow is not ready: {error}", 4)


def drop_hold_rules() -> None:
    # Adding the table first makes deleting it work whether it existed or not.
    with contextlib.suppress(FailoverError):
        run(["nft", f"add table {HOLD_TABLE}; delete table {HOLD_TABLE}"])


def hold_clients(cfg: Config) -> None:
    with contextlib.suppress(FailoverError):
        release_clients()
        for cidr in cfg.vip_addresses:
            address = ipaddress.ip_interface(cidr).ip
            held = f"held{address.version} {{ {address} timeout {HOLD_SECONDS}s }}"
            run(["nft", f"add element {HOLD_TABLE} {held}"])


def release_clients() -> None:
    with contextlib.suppress(FailoverError):
        run(["nft", f"flush set {HOLD_TABLE} held4; flush set {HOLD_TABLE} held6"])


# --- the cluster's IP address -----------------------------------------------


def gratuitous_arp(mac: bytes, address: ipaddress.IPv4Address) -> bytes:
    """An ARP announcement telling the network that address now lives at mac."""
    broadcast = b"\xff" * 6
    ethernet = broadcast + mac + struct.pack("!H", 0x0806)
    header = struct.pack("!HHBBH", 1, 0x0800, 6, 4, 1)
    return ethernet + header + mac + address.packed + broadcast + address.packed


def neighbour_advertisement(mac: bytes, address: ipaddress.IPv6Address) -> bytes:
    """The IPv6 counterpart. The kernel fills in the checksum."""
    override = 0x20000000
    return (
        struct.pack("!BBHI", 136, 0, 0, override) + address.packed + struct.pack("!BB", 2, 1) + mac
    )


def announce(interface: str, cidr: str) -> None:
    address = ipaddress.ip_interface(cidr).ip
    mac = bytes.fromhex(
        Path(f"/sys/class/net/{interface}/address").read_text().strip().replace(":", "")
    )
    if isinstance(address, ipaddress.IPv4Address):
        with socket.socket(socket.AF_PACKET, socket.SOCK_RAW) as sock:
            sock.bind((interface, 0))
            sock.send(gratuitous_arp(mac, address))
        return
    with socket.socket(socket.AF_INET6, socket.SOCK_RAW, socket.IPPROTO_ICMPV6) as sock:
        index = socket.if_nametoindex(interface)
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF, index)
        # Receivers drop neighbour discovery packets with any other hop limit.
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 255)
        sock.sendto(neighbour_advertisement(mac, address), ("ff02::1", 0, 0, index))


def present_addresses(interface: str) -> set[str]:
    data = json.loads(run(["ip", "-json", "address", "show", "dev", interface], timeout=10))
    return {item["local"] for link in data for item in link.get("addr_info", [])}


def add_address(interface: str, cidr: str) -> None:
    # Only the containers send from this address, and mailcow's netfilter takes
    # care of that. The host itself must keep using its own.
    extra = ["nodad", "preferred_lft", "0"] if ":" in cidr else []
    run(["ip", "address", "replace", cidr, "dev", interface, *extra], timeout=10)
    for _ in range(3):
        announce(interface, cidr)


def taken_addresses(cfg: Config) -> set[tuple[str, str]]:
    """Cluster addresses on this node, as pairs of interface and address.

    These may be others than in the config if somebody has just changed it. An
    address that stays behind would be on both nodes after the next failover.
    """
    cidrs = set(cfg.vip_addresses)
    with contextlib.suppress(OSError):
        cidrs.update(ADDRESS_FILE.read_text().split())
    ours = {str(ipaddress.ip_interface(cidr).ip) for cidr in cidrs}
    return {
        (link["ifname"], f"{item['local']}/{item['prefixlen']}")
        for link in json.loads(run(["ip", "-json", "address", "show"], timeout=10))
        for item in link.get("addr_info", [])
        if item.get("local") in ours
    }


def drop_addresses(taken: Iterable[tuple[str, str]]) -> None:
    for interface, cidr in taken:
        run(["ip", "address", "del", cidr, "dev", interface], timeout=10)


def take_addresses(cfg: Config) -> None:
    drop_addresses(taken_addresses(cfg) - {(cfg.vip_interface, cidr) for cidr in cfg.vip_addresses})
    RUN_DIR.mkdir(exist_ok=True)
    ADDRESS_FILE.write_text("\n".join(cfg.vip_addresses) + "\n")
    for cidr in cfg.vip_addresses:
        add_address(cfg.vip_interface, cidr)


def give_up_addresses(cfg: Config) -> None:
    drop_addresses(taken_addresses(cfg))
    ADDRESS_FILE.unlink(missing_ok=True)


def keep_addresses(cfg: Config) -> None:
    """Put the addresses back if something takes them away, and announce them."""
    last_announce = time.monotonic()
    while True:
        time.sleep(2)
        try:
            present = present_addresses(cfg.vip_interface)
            for cidr in cfg.vip_addresses:
                if str(ipaddress.ip_interface(cidr).ip) not in present:
                    # systemd-networkd drops addresses it did not set when it is
                    # restarted, for example by an unattended upgrade.
                    log(f"{cidr} disappeared from {cfg.vip_interface}, adding it back", 4)
                    add_address(cfg.vip_interface, cidr)
            if time.monotonic() - last_announce >= 60:
                last_announce = time.monotonic()
                for cidr in cfg.vip_addresses:
                    announce(cfg.vip_interface, cidr)
        except Exception as error:
            log(f"while checking the cluster address: {error or repr(error)}", 4)


# --- talking to the other mail server ---------------------------------------


def ssh_command(cfg: Config, verb: str, keepalive: int = 15) -> list[str]:
    """A node that falls silent is given up after three times `keepalive` seconds."""
    return [
        "ssh", "-F", "none", "-i", str(SSH_KEY), "-p", str(cfg.peer_ssh_port),
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=5",
        "-o", f"ServerAliveInterval={keepalive}",
        "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={KNOWN_HOSTS}",
        "-o", "HostKeyAlias=peer",
        f"{PEER_USER}@{cfg.peer_address}", verb,
    ]  # fmt: skip


def ask_peer(cfg: Config, verb: str) -> dict[str, Any]:
    answer: dict[str, Any] = json.loads(run(ssh_command(cfg, verb, keepalive=2), timeout=30))
    return answer


def fingerprints(inspected: Iterable[dict[str, Any]]) -> dict[str, str]:
    """Map image names to a hash of their layers.

    Docker has two image stores that give the same image different IDs, and the
    nodes may not use the same one. The layers are the same in both.
    """
    return {
        name: hashlib.sha256("".join(image["RootFS"]["Layers"]).encode()).hexdigest()
        for image in inspected
        for name in image.get("RepoTags") or []
    }


def local_images() -> dict[str, str]:
    ids = set(run(["docker", "image", "ls", "--quiet", "--no-trunc"]).split())
    if not ids:
        return {}
    return fingerprints(json.loads(run(["docker", "image", "inspect", *sorted(ids)])))


def cmd_peer(cfg: Config, args: argparse.Namespace) -> None:
    """Answer the other node. The only thing its SSH key is allowed to run."""
    if args.verb == "report":
        print(json.dumps(local_report(cfg)))
    elif args.verb == "images":
        print(json.dumps(local_images()))
    elif args.verb == "load-images":
        run(["docker", "load", "--quiet"], timeout=3600, stdin=sys.stdin.buffer)
        print(json.dumps(local_images()))
    elif args.verb == "drop-old-images":
        for name in superseded_images(json.load(sys.stdin), local_images()):
            run(["docker", "image", "rm", name])
        run(["docker", "image", "prune", "--force"], timeout=300)
        print(json.dumps(local_images()))


def outdated_images(
    wanted: Iterable[str], here: dict[str, str], there: dict[str, str]
) -> list[str]:
    """Images the other node lacks, or has in a different build.

    Some of mailcow's tags move (mariadb:10.11 for one). Comparing the content
    keeps the standby from starting an older database server on newer files.
    """
    return sorted({name for name in wanted if name in here and there.get(name) != here[name]})


def superseded_images(wanted: Iterable[str], present: Iterable[str]) -> list[str]:
    """Other versions of the images mailcow uses now. Unrelated images stay."""
    wanted = set(wanted)
    repositories = {name.rpartition(":")[0] for name in wanted}
    return sorted(
        name for name in present if name not in wanted and name.rpartition(":")[0] in repositories
    )


def normalise_reference(reference: str) -> str:
    """Write image names the way `docker image ls` does."""
    name, _, digest = reference.partition("@")
    if digest:
        return reference
    return name if ":" in name.rpartition("/")[2] else f"{name}:latest"


def stack_images(cfg: Config) -> list[str]:
    return [normalise_reference(line) for line in compose(cfg, "config", "--images").split()]


def cmd_sync_images(cfg: Config, _args: argparse.Namespace) -> None:
    """Send images the standby lacks straight from this node, without a registry."""
    if not Drbd.read(cfg).active:
        log("this node is not active, nothing to do")
        return
    wanted, here, there = stack_images(cfg), local_images(), ask_peer(cfg, "images")
    missing = outdated_images(wanted, here, there)
    if missing:
        log(f"sending {len(missing)} images to {cfg.peer_name}: {', '.join(missing)}")
        with subprocess.Popen(["docker", "save", *missing], stdout=subprocess.PIPE) as save:
            answer = run(ssh_command(cfg, "load-images"), timeout=3600, stdin=save.stdout)
        if save.returncode != 0:
            raise FailoverError("docker save failed")
        there = json.loads(answer)
        left = outdated_images(wanted, here, there)
        if left:
            raise FailoverError(f"{cfg.peer_name} still lacks {', '.join(left)}")
    old = superseded_images(wanted, there)
    if old:
        log(f"deleting {len(old)} old images on {cfg.peer_name}: {', '.join(old)}")
        with tempfile.TemporaryFile() as file:
            file.write(json.dumps(wanted).encode())
            file.seek(0)
            run(ssh_command(cfg, "drop-old-images"), timeout=600, stdin=file)
    log(f"{cfg.peer_name} has all images")


# --- status -----------------------------------------------------------------


class Severity(enum.IntEnum):
    OK = 0
    WARNING = 1
    CRITICAL = 2


def tool_version() -> str:
    """The version and a hash of this file, which can differ between two servers."""
    return f"{__version__}-{hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:8]}"


def next_kernel_problem() -> str | None:
    """Notice a new kernel that would boot without DRBD 9."""

    def by_version(name: str) -> list[str | int]:
        return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name)]

    # Like GRUB, take the highest version. A link to it in /boot is optional.
    installed = [path.name.removeprefix("vmlinuz-") for path in BOOT_DIR.glob("vmlinuz-*")]
    kernel = max(installed, key=by_version, default=os.uname().release)
    try:
        version = run(["modinfo", "-k", kernel, "-F", "version", "drbd"], timeout=10).strip()
    except FailoverError:
        version = ""
    if version.startswith("9."):
        return None
    return f"kernel {kernel} has no DRBD 9 module, this node will not rejoin after a reboot"


def reactor_files(cfg: Config) -> tuple[Path, Path]:
    """drbd-reactor's config for mailcow, and what it generates when it reads that."""
    return (
        Path(f"/etc/drbd-reactor.d/{cfg.resource}.toml"),
        Path(f"/run/systemd/system/drbd-services@{cfg.resource}.target.d/reactor.conf"),
    )


def takeover_problem(cfg: Config) -> str | None:
    """Why drbd-reactor on this node would not start mailcow, if it would not."""

    def show(unit: str, name: str) -> str:
        return run(["systemctl", "show", "--value", f"--property={name}", unit]).strip()

    if show("drbd-reactor.service", "ActiveState") != "active":
        return "drbd-reactor is not running"
    config, generated = reactor_files(cfg)
    if not config.exists():
        return "drbd-reactor has no config for mailcow"
    if not generated.exists():
        return "drbd-reactor has not read its config, run 'systemctl reload drbd-reactor'"
    if show(f"drbd-services@{cfg.resource}.target", "LoadState") == "masked":
        return "mailcow was moved away and is still blocked from coming back"
    return None


def listening_programs() -> list[tuple[str, str, str]]:
    """Address, port and name of all programs here that wait for TCP connections."""
    options = ["--no-header", "--listening", "--tcp", "--numeric", "--processes"]
    found = []
    for line in run(["ss", *options], timeout=10).splitlines():
        address, _, port = line.split()[3].rpartition(":")
        program = re.search(r'"([^"]+)"', line)
        found.append((address.strip("[]"), port, program[1] if program else "unknown"))
    return found


def port_conflicts(
    wanted: Iterable[Sequence[str]], listening: Iterable[Sequence[str]]
) -> list[str]:
    """Ports that mailcow could not use on a server, and the program that has them."""
    everywhere = ("", "*", "0.0.0.0", "::")
    taken = {
        int(port): program
        for address, port in wanted
        for other, used, program in listening
        if port == used and (address == other or address in everywhere or other in everywhere)
    }
    return [f"{port} ({program})" for port, program in sorted(taken.items())]


def requirements(cfg: Config, images: dict[str, str]) -> dict[str, Any]:
    """What the other node must have to run the mailcow that runs here."""
    return {
        "ports": published_ports(compose_model(cfg)),
        "images": {name: images[name] for name in stack_images(cfg) if name in images},
    }


def local_report(cfg: Config) -> dict[str, Any]:
    """What this node knows about itself."""
    report: dict[str, Any] = {
        "node": os.uname().nodename,
        "version": tool_version(),
        "docker": None,
        "drbd_module": None,
        "unconnected": [],
        "quorum": None,
        "stack": read_stack_state(),
        "service": None,
        "listening": [],
        "images": None,
        "needs": None,
        "maintenance": maintenance_reason(cfg),
        "kernel_problem": next_kernel_problem(),
        "takeover_problem": takeover_problem(cfg),
        "outside": outside_reachable(cfg),
        "addresses": sorted(cidr for _, cidr in taken_addresses(cfg)),
    }
    with contextlib.suppress(OSError):
        report["drbd_module"] = Path("/sys/module/drbd/version").read_text().strip()
    with contextlib.suppress(FailoverError):
        peers = Drbd.read(cfg).peers
        report["unconnected"] = [peer.name for peer in peers if not peer.connected]
    with contextlib.suppress(FailoverError):
        settings = json.loads(run(["drbdsetup", "show", cfg.resource, "--json"], timeout=10))
        report["quorum"] = settings[0]["options"]["quorum"]
    with contextlib.suppress(FailoverError):
        show = ["systemctl", "show", "--value", "--property=ActiveState"]
        report["service"] = run([*show, "mailcow-failover.service"], timeout=10).strip()
    with contextlib.suppress(FailoverError):
        report["listening"] = listening_programs()
    with contextlib.suppress(FailoverError, ValueError):
        report["docker"] = run(
            ["docker", "version", "--format", "{{.Server.Version}}"], timeout=10
        ).strip()
        report["images"] = local_images()
        if report["stack"]:
            report["needs"] = requirements(cfg, report["images"])
    return report


@dataclasses.dataclass(frozen=True)
class Overview:
    """Everything `status` and `check` look at, from the node they run on."""

    drbd: Drbd
    here: dict[str, Any]
    there: dict[str, Any] | None


@dataclasses.dataclass(frozen=True)
class Finding:
    severity: Severity
    text: str
    # True if the other node may be unable to take over, or would lose data.
    blocks_move: bool = False


def gather(cfg: Config) -> Overview:
    """Look at both mail servers, and again if mailcow has moved in the meantime."""
    for _ in range(3):
        view = look_around(cfg)
        if Drbd.read(cfg).roles == view.drbd.roles:
            break
    return view


def look_around(cfg: Config) -> Overview:
    drbd = Drbd.read(cfg)
    here = local_report(cfg)
    try:
        return Overview(drbd, here, ask_peer(cfg, "report"))
    except (FailoverError, ValueError):
        return Overview(drbd, here, None)


def assess(cfg: Config, view: Overview) -> list[Finding]:
    """List what is wrong now or would go wrong in a failover, worst first."""
    found: list[Finding] = []

    def critical(text: str, *, blocks_move: bool = False) -> None:
        found.append(Finding(Severity.CRITICAL, text, blocks_move))

    def warning(text: str, *, blocks_move: bool = False) -> None:
        found.append(Finding(Severity.WARNING, text, blocks_move))

    drbd, here, there = view.drbd, view.here, view.there
    peer = drbd.peer(cfg.peer_name)
    if not drbd.quorum:
        critical(f"{here['node']} has lost quorum")
    if drbd.disk != "UpToDate":
        critical(f"the disk on {here['node']} is {describe_disk(drbd.disk, peer)}")
    if peer is None or not peer.connected:
        critical(
            f"{cfg.peer_name} is not connected, there is no second copy of new mail",
            blocks_move=True,
        )
    elif peer.disk != "UpToDate":
        critical(
            f"the disk on {cfg.peer_name} is {describe_disk(peer.disk, peer)}",
            blocks_move=True,
        )
    reports = [report for report in (here, there) if report]
    for other in drbd.peers:
        if other.name == cfg.peer_name:
            continue
        alone = [item["node"] for item in reports if other.name in item.get("unconnected", ())]
        rest = [item["node"] for item in reports if item["node"] not in alone]
        if alone and rest:
            warning(
                f"{alone[0]} is not connected to tie-breaker {other.name}, so it cannot run "
                f"mailcow without {rest[0]}"
            )
        elif alone:
            warning(f"tie-breaker {other.name} is not connected, the next failure stops mail")

    peer_active = peer is not None and peer.role == "Primary"
    active = here if drbd.active else there if peer_active else None
    if not drbd.active and not peer_active:
        critical("no node is active, mail is down")
    elif active is not None:
        stack = active.get("stack") or {}
        state = stack.get("state", "starting or stopping")
        if state == "unhealthy":
            critical(f"mailcow is unhealthy: {'; '.join(stack.get('critical', []))}")
        elif not stack and active.get("service") in ("inactive", "failed"):
            critical(f"{active['node']} has the disk, but mailcow is not running there")
        elif state != "healthy" and not state.startswith("maintenance"):
            warning(f"mailcow is {state}")
        # Without a state, mailcow has not got that far yet or has just let go.
        present = active.get("addresses", ()) if stack else cfg.vip_addresses
        for cidr in sorted(set(cfg.vip_addresses) - set(present)):
            critical(f"{active['node']} does not have the cluster address {cidr}")
        for problem in stack.get("warnings", []):
            warning(problem)
        for volume in stack.get("unreplicated", []):
            critical(
                f"volume {volume} is not on the replicated disk, a failover would lose it",
                blocks_move=True,
            )

    if there is None and peer and peer.connected:
        warning(f"cannot reach {cfg.peer_name} over SSH to check it", blocks_move=True)
    for name, label in (("docker", "Docker"), ("drbd_module", "DRBD"), ("version", "tool")):
        if there and there.get(name) and here.get(name) and there[name] != here[name]:
            warning(
                f"{label} versions differ: {here['node']} has {here[name]}, "
                f"{there['node']} has {there[name]}"
            )
    for report in reports:
        idle = report is not active
        if idle and not report.get("docker"):
            critical(f"Docker is not running on {report['node']}", blocks_move=True)
        if idle and report.get("outside") is False:
            critical(f"{report['node']} cannot reach {cfg.ping_address}", blocks_move=True)
        if idle and report.get("addresses"):
            critical(f"{report['node']} is not active but has {', '.join(report['addresses'])}")
        if report.get("takeover_problem"):
            critical(f"{report['node']}: {report['takeover_problem']}", blocks_move=idle)
        if report.get("quorum") == "off":
            critical(
                f"quorum is switched off on {report['node']}, so both servers could become "
                "active at once. Run the playbook to switch it on again"
            )
        if report.get("maintenance"):
            warning(f"maintenance on {report['node']}: {report['maintenance']}")
        if report.get("kernel_problem"):
            warning(f"{report['node']}: {report['kernel_problem']}")
        needs = (active or {}).get("needs")
        if needs and idle and not report.get("stack"):
            busy = port_conflicts(needs["ports"], report.get("listening") or [])
            if busy:
                critical(
                    f"mailcow cannot start on {report['node']}, because other programs use "
                    f"its ports: {', '.join(busy)}",
                    blocks_move=True,
                )
            wanted, present = needs["images"], report.get("images")
            missing = [] if present is None else outdated_images(wanted, wanted, present)
            if missing:
                warning(
                    f"{report['node']} lacks {len(missing)} current images, "
                    "a failover would have to download them"
                )
    return sorted(found, key=lambda finding: -finding.severity)


def cmd_status(cfg: Config, args: argparse.Namespace) -> None:
    view = gather(cfg)
    findings = assess(cfg, view)
    if not args.json:
        print(render_status(cfg, view, findings))
        return
    data = {
        "drbd": dataclasses.asdict(view.drbd),
        "here": view.here,
        "there": view.there,
        "findings": [
            {"severity": finding.severity.name.lower(), "text": finding.text}
            for finding in findings
        ],
    }
    print(json.dumps(data, indent=2))


def render_status(cfg: Config, view: Overview, findings: Sequence[Finding]) -> str:
    def role_name(role: str) -> str:
        return {"Primary": "active", "Secondary": "standby"}.get(role, role.lower())

    drbd, here = view.drbd, view.here
    rows = [(here["node"], role_name(drbd.role), drbd.disk, describe_stack(here, drbd.role))]
    for peer in drbd.peers:
        if not peer.connected:
            note = "not connected"
        elif peer.diskless:
            note = "connected"
        elif peer.disk != "UpToDate":
            note = f"{peer.synced:.1f}% in sync"
        else:
            note = describe_stack(view.there, peer.role)
        if peer.name == cfg.peer_name:
            rows.append((peer.name, role_name(peer.role), peer.disk, note))
        else:
            rows.append((peer.name, "tie-breaker", "-", note))
    width = [max(len(row[column]) for row in rows) for column in range(3)]
    lines = [
        f"{name:{width[0]}}  {role:{width[1]}}  {disk:{width[2]}}  {note}"
        for name, role, disk, note in rows
    ]
    lines.append("")
    lines.append(f"address  {', '.join(cfg.vip_addresses)}")
    lines.append(f"quorum   {'yes' if drbd.quorum else 'NO'}")
    lines.append("")
    if findings:
        lines.extend(f"{item.severity.name.lower():8}  {item.text}" for item in findings)
    else:
        lines.append("ok  mail is running and a failover would work")
    return "\n".join(lines)


def describe_disk(state: str, peer: Peer | None) -> str:
    """The state of either disk, with the progress if it is being filled."""
    return f"{state} ({peer.synced:.1f}% in sync)" if peer and state == "Inconsistent" else state


def describe_stack(report: dict[str, Any] | None, role: str) -> str:
    if report is None:
        return "no answer"
    stack = report.get("stack") or {}
    if not stack:
        if not report.get("docker"):
            return "Docker is not running"
        return "mailcow is not running" if role == "Primary" else "ready"
    return f"mailcow {stack['state']} for {describe_age(time.time() - stack['since'])}"


def describe_age(seconds: float) -> str:
    minutes = int(seconds / 60)
    if minutes < 2:
        # Never negative, although the clocks of two servers are not exactly the same.
        return f"{max(seconds, 0):.0f} s"
    if minutes < 120:
        return f"{minutes} min"
    if minutes < 48 * 60:
        return f"{minutes // 60} h"
    return f"{minutes // (24 * 60)} d"


def cmd_check(cfg: Config, _args: argparse.Namespace) -> int:
    """One line and an exit code, in the form monitoring systems expect."""
    findings = assess(cfg, gather(cfg))
    if not findings:
        print("OK - mail is running and a failover would work")
        return Severity.OK
    worst = findings[0].severity
    print(f"{worst.name} - {'; '.join(finding.text for finding in findings)}")
    return worst


# --- commands for the operator ----------------------------------------------


def require_active(cfg: Config) -> Drbd:
    drbd = Drbd.read(cfg)
    if not drbd.active:
        active = next((peer.name for peer in drbd.peers if peer.role == "Primary"), None)
        where = f"run this on {active}" if active else "no node is active"
        raise FailoverError(f"{os.uname().nodename} is not the active node, {where}")
    return drbd


def cmd_switchover(cfg: Config, args: argparse.Namespace) -> None:
    """Move mailcow to the other node on purpose."""
    require_active(cfg)
    if not args.force:
        blockers = [item.text for item in assess(cfg, gather(cfg)) if item.blocks_move]
        if blockers:
            raise FailoverError(
                f"not moving mailcow, because {cfg.peer_name} may not be able to run it:\n  "
                + "\n  ".join(blockers)
                + "\nUse --force to do it anyway."
            )
        users = processes_using(cfg)
        if users:
            raise FailoverError(
                f"not moving mailcow, because this would end: {describe_processes(users)}\n"
                f"They use {cfg.mountpoint}. A shell does so if it is in {cfg.project_dir}.\n"
                "Leave that directory and try again, or use --force."
            )
        cmd_sync_images(cfg, args)
    begun = time.monotonic()
    print(f"stopping mailcow here and handing over to {cfg.peer_name}", flush=True)
    evict(cfg, wait=True)
    while time.monotonic() - begun < cfg.start_timeout:
        with contextlib.suppress(FailoverError, ValueError):
            report = ask_peer(cfg, "report")
            if (report.get("stack") or {}).get("state") == "healthy":
                print(f"mailcow is up on {cfg.peer_name} after {time.monotonic() - begun:.0f}s")
                return
        # The other node had the disk when `evict` returned, or it never will.
        peer = Drbd.read(cfg).peer(cfg.peer_name)
        if peer is None or peer.role != "Primary":
            raise FailoverError(
                f"{cfg.peer_name} could not take over. Both servers keep trying, and "
                "'mailcow-failover status' shows which one succeeds. To see the reason, run "
                f"'journalctl -u drbd-reactor -u mailcow-failover' on {cfg.peer_name}"
            )
        time.sleep(1)
    raise FailoverError(
        f"mailcow did not become healthy on {cfg.peer_name}, see 'mailcow-failover status'"
    )


def cmd_maintenance(cfg: Config, args: argparse.Namespace) -> None:
    if args.mode == "on":
        RUN_DIR.mkdir(exist_ok=True)
        MAINTENANCE_FILE.write_text(f"{args.reason}\n")
    elif args.mode == "off":
        MAINTENANCE_FILE.unlink(missing_ok=True)
    reason = maintenance_reason(cfg)
    print(f"maintenance is on: {reason}" if reason else "maintenance is off")


def cmd_up(cfg: Config, _args: argparse.Namespace) -> None:
    """Like `docker compose up -d`, with all volumes on the replicated disk."""
    require_active(cfg)
    with maintenance("applying changes"):
        apply_changes(cfg)


def cmd_update(cfg: Config, args: argparse.Namespace) -> None:
    """Run mailcow's update.sh the way a replicated setup needs it."""
    require_active(cfg)
    with maintenance("mailcow update"):
        # --skip-start leaves the start to us, after any volume the new version
        # adds has been put on the replicated disk.
        env = {**os.environ, "PWD": str(cfg.project_dir)}
        script = ["./update.sh", "--skip-start", *args.arguments]
        done = subprocess.run(script, cwd=cfg.project_dir, env=env, check=False)
        print("starting mailcow", flush=True)
        apply_changes(cfg)
    if done.returncode != 0:
        raise FailoverError(
            f"update.sh ended with exit code {done.returncode}, mailcow is running again"
        )
    cmd_sync_images(cfg, args)


def cmd_is_active(cfg: Config, _args: argparse.Namespace) -> int:
    """For cron jobs that should only run where mailcow runs."""
    return 0 if Drbd.read(cfg).active and os.path.ismount(cfg.mountpoint) else 1


# --- command line -----------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mailcow-failover", description="Operate a mailcow failover pair."
    )
    parser.add_argument("--version", action="version", version=tool_version())
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    def add(
        name: str, handler: Callable[..., int | None], text: str | None = None
    ) -> argparse.ArgumentParser:
        # Without a help text argparse leaves the command out of the list.
        command = (
            commands.add_parser(name, help=text, description=text)
            if text
            else commands.add_parser(name)
        )
        command.set_defaults(handler=handler)
        return command

    add("status", cmd_status, "show both nodes and anything that needs attention").add_argument(
        "--json", action="store_true"
    )
    add("check", cmd_check, "one-line result with an exit code, for monitoring")
    add("switchover", cmd_switchover, "move mailcow to the other node").add_argument(
        "--force", action="store_true", help="move even if the other node looks unfit"
    )
    mode = add("maintenance", cmd_maintenance, "pause repairs and health-based failovers")
    mode.add_argument("mode", choices=("on", "off", "show"), nargs="?", default="show")
    mode.add_argument("reason", nargs="?", default="requested by the operator")
    add("up", cmd_up, "apply changes to mailcow.conf or the Compose files")
    add("update", cmd_update, "update mailcow, any arguments go to its update.sh")
    add("sync-images", cmd_sync_images, "copy container images to the standby")
    add("is-active", cmd_is_active, "exit 0 on the active node, for cron jobs")

    # Used by systemd and by the other node.
    add("run", cmd_run)
    add("teardown", cmd_teardown)
    add("boot", cmd_boot)
    add("peer", cmd_peer).add_argument("verb", choices=PEER_VERBS)
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = build_parser()
    args, others = parser.parse_known_args(argv)
    if args.command == "update":
        args.arguments = others
    elif others:
        parser.error(f"unrecognized arguments: {' '.join(others)}")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if os.geteuid() != 0:
            raise FailoverError("this needs root rights")
        # Do not keep the disk busy ourselves when called from mailcow's directory.
        os.chdir("/")
        return int(args.handler(Config.load(), args) or 0)
    except (FailoverError, OSError) as error:
        print(f"mailcow-failover: {error}", file=sys.stderr)
        # 3 means "unknown" to monitoring systems.
        return 3 if args.command == "check" else 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())

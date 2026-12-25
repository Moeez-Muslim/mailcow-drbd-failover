import contextlib
import dataclasses
import http.server
import ipaddress
import json
import os
import socket
import threading
import time
from pathlib import Path

import mailcow_failover as mf
import pytest

SETTINGS = {
    "resource": "mailcow",
    "mountpoint": "/srv/mailcow",
    "project_dir": "/opt/mailcow-dockerized",
    "project_name": "mailcowdockerized",
    "vip_interface": "eth0",
    "vip_addresses": ["192.0.2.10/24"],
    "peer_name": "mail-b",
    "peer_address": "10.0.0.12",
}

IPV4_SUBNET = "172.22.1.0/24"
IPV6_SUBNET = "fd4d:6169:6c63:6f77::/64"


@pytest.fixture
def cfg(tmp_path):
    return mf.Config.from_dict(
        SETTINGS | {"mountpoint": str(tmp_path / "srv"), "project_dir": str(tmp_path / "mailcow")}
    )


def standby(**changes):
    """The other mail server, as DRBD on the active node sees it."""
    peer = {
        "name": "mail-b",
        "connected": True,
        "role": "Secondary",
        "disk": "UpToDate",
        "diskless": False,
        "synced": 100.0,
    }
    return mf.Peer(**(peer | changes))


def drbd(peer=None, *, role="Primary", disk="UpToDate", quorum=True, witness_connected=True):
    witness = mf.Peer("witness", witness_connected, "Secondary", "Diskless", True, 0.0)
    return mf.Drbd(role, disk, quorum, (peer or standby(), witness))


def report(node, **changes):
    return {
        "node": node,
        "version": "0.1.0",
        "docker": "29.10.2",
        "drbd_module": "9.3.4",
        "unconnected": [],
        "quorum": "majority",
        "stack": {},
        "service": "active" if changes.get("stack") else "inactive",
        "listening": [["0.0.0.0", "22", "sshd"]],
        "images": {},
        "needs": None,
        "maintenance": None,
        "kernel_problem": None,
        "takeover_problem": None,
        "outside": True,
        "addresses": ["192.0.2.10/24"] if changes.get("stack") else [],
    } | changes


def stack(**changes):
    return {
        "state": "healthy",
        "since": time.time(),
        "critical": [],
        "warnings": [],
        "unreplicated": [],
    } | changes


class TestConfig:
    def test_defaults_and_types(self):
        cfg = mf.Config.from_dict(SETTINGS)
        assert cfg.volume_root == Path("/srv/mailcow/volumes")
        assert cfg.vip_addresses == ("192.0.2.10/24",)
        assert "postfix-mailcow" in cfg.critical_services

    def test_addresses_are_written_the_way_ip_prints_them(self):
        cfg = mf.Config.from_dict(SETTINGS | {"vip_addresses": ["2001:DB8:0:0::10/64"]})
        assert cfg.vip_addresses == ("2001:db8::10/64",)

    def test_a_typo_is_not_ignored(self):
        with pytest.raises(mf.FailoverError, match="failover_atfer"):
            mf.Config.from_dict(SETTINGS | {"failover_atfer": 60})

    def test_missing_settings_are_named(self):
        incomplete = {key: value for key, value in SETTINGS.items() if key != "peer_address"}
        with pytest.raises(mf.FailoverError, match="peer_address"):
            mf.Config.from_dict(incomplete)


class TestDrbd:
    def test_parses_real_output(self):
        """drbd-status.json was taken from a standby during its first sync."""
        text = (Path(__file__).parent / "drbd-status.json").read_text()
        state = mf.Drbd.parse(text)
        assert not state.active
        assert state.disk == "UpToDate"
        assert state.quorum
        other = state.peer("lima-mcha-b")
        assert other.connected
        assert other.disk == "Inconsistent"
        assert 80 < other.synced < 100
        assert not other.diskless
        assert state.peer("lima-mcha-w").diskless

    def test_unknown_peer(self):
        assert drbd().peer("nobody") is None


class TestVolumes:
    target = Path("/srv/mailcow/volumes/vmail-vol-1")

    def plan(self, spec=None, existing=None, target_has_data=False):
        return mf.plan_volume(spec or {"name": "x"}, existing, self.target, target_has_data)

    def test_new_volume_is_created_on_the_replicated_disk(self):
        assert self.plan() is mf.VolumeStep.CREATE

    def test_mapped_volume_is_left_alone(self):
        existing = {"Options": {"device": str(self.target)}}
        assert self.plan(existing=existing, target_has_data=True) is mf.VolumeStep.KEEP

    def test_volume_created_behind_our_back_is_copied_over(self):
        assert self.plan(existing={"Options": None}) is mf.VolumeStep.ADOPT

    def test_replicated_data_wins_over_a_stale_local_volume(self):
        step = self.plan(existing={"Options": None}, target_has_data=True)
        assert step is mf.VolumeStep.DISPLACE

    @pytest.mark.parametrize(
        ("spec", "existing"),
        [
            ({"name": "x", "external": True}, None),
            ({"name": "x", "driver_opts": {"type": "nfs"}}, None),
            ({"name": "x"}, {"Options": {"device": "/data"}}),
        ],
    )
    def test_volumes_the_operator_placed_are_not_touched(self, spec, existing):
        assert self.plan(spec=spec, existing=existing) is mf.VolumeStep.FOREIGN

    def test_displacing_keeps_the_files(self, tmp_path, monkeypatch):
        commands = []
        monkeypatch.setattr(mf, "run", lambda argv, **_: commands.append(argv) or "")
        monkeypatch.setattr(mf, "DISPLACED_DIR", tmp_path / "displaced")
        data = tmp_path / "_data"
        data.mkdir()
        (data / "mail").write_text("important")
        mf.displace_volume("vmail", data)
        kept = list((tmp_path / "displaced").glob("vmail-*/mail"))
        assert [file.read_text() for file in kept] == ["important"]
        assert commands == [["docker", "volume", "rm", "vmail"]]

    def test_unreplicated_volumes(self, cfg, monkeypatch):
        volumes = [
            {"Name": "good", "Options": {"device": f"{cfg.mountpoint}/volumes/good"}},
            {"Name": "plain", "Options": None},
            {"Name": "elsewhere", "Options": {"device": f"{cfg.mountpoint}-old/volumes/x"}},
        ]
        monkeypatch.setattr(
            mf, "run", lambda argv, **_: json.dumps(volumes) if "inspect" in argv else "a b c"
        )
        assert mf.unreplicated_volumes(cfg) == ["plain", "elsewhere"]


class TestContainers:
    @staticmethod
    def judge(**states):
        containers = {
            name.replace("_", "-"): {"state": state, "status": status}
            for name, (state, status) in states.items()
        }
        return mf.judge_containers(containers, ["postfix-mailcow"])

    def test_missing_critical_container(self):
        assert self.judge().critical == ["postfix-mailcow has no container"]

    @pytest.mark.parametrize(
        ("state", "status", "bad"),
        [
            ("running", "Up 2 hours", False),
            ("running", "Up 1 hour (healthy)", False),
            ("running", "Up 5 seconds (health: starting)", False),
            ("running", "Up 1 hour (unhealthy)", True),
            ("restarting", "Restarting (1) 3 seconds ago", True),
            ("exited", "Exited (137) 1 minute ago", True),
        ],
    )
    def test_states(self, state, status, bad):
        health = self.judge(postfix_mailcow=(state, status))
        assert bool(health.critical) is bad
        assert not health.warnings

    def test_other_containers_only_warn(self):
        health = self.judge(
            postfix_mailcow=("running", "Up"), olefy_mailcow=("exited", "Exited (1)")
        )
        assert not health.critical
        assert health.warnings == ["olefy-mailcow is exited"]


class TestGreeting:
    @pytest.fixture
    def server(self):
        listener = socket.create_server(("127.0.0.1", 0))

        def serve(greeting):
            def answer():
                connection, _ = listener.accept()
                # The client may hang up first.
                with connection, contextlib.suppress(OSError):
                    connection.sendall(greeting)
                    connection.recv(64)

            threading.Thread(target=answer, daemon=True).start()
            return listener.getsockname()[1]

        yield serve
        listener.close()

    def test_expected_greeting(self, server):
        port = server(b"220 mail ESMTP\r\n")
        mf.probe_greeting("127.0.0.1", port, "220", "QUIT", timeout=2)

    def test_wrong_greeting(self, server):
        port = server(b"421 go away\r\n")
        with pytest.raises(mf.FailoverError, match="421"):
            mf.probe_greeting("127.0.0.1", port, "220", "QUIT", timeout=2)

    def test_nobody_listens(self):
        with socket.create_server(("127.0.0.1", 0)) as closed:
            port = closed.getsockname()[1]
        with pytest.raises(mf.FailoverError, match="no answer"):
            mf.probe_greeting("127.0.0.1", port, "220", "QUIT", timeout=2)


class TestDeadLocks:
    @pytest.fixture
    def mailbox(self, tmp_path):
        box = tmp_path / "example.org" / "user" / "Maildir"
        for folder in (box, box / ".Sent"):
            for name in ("cur", "new", "tmp"):
                (folder / name).mkdir(parents=True)
            (folder / "dovecot-uidlist").touch()
        return box

    @staticmethod
    def lock(folder, modified):
        path = folder / "dovecot-uidlist.lock"
        path.write_text("812:c4dc42312c22")
        os.utime(path, (modified, modified))
        return path

    def test_deletes_locks_from_before_the_start(self, tmp_path, mailbox):
        locks = [self.lock(folder, modified=90) for folder in (mailbox, mailbox / ".Sent")]
        mf.drop_dead_locks(tmp_path, started=100)
        assert not any(lock.exists() for lock in locks)
        assert (mailbox / "dovecot-uidlist").exists()

    def test_keeps_locks_of_the_new_dovecot(self, tmp_path, mailbox):
        lock = self.lock(mailbox, modified=101)
        mf.drop_dead_locks(tmp_path, started=100)
        assert lock.exists()

    def test_does_not_look_through_the_messages(self, tmp_path, mailbox):
        message = self.lock(mailbox / "cur", modified=90)
        mf.drop_dead_locks(tmp_path, started=100)
        assert message.exists()


class TestLoginBackend:
    @pytest.fixture
    def answer(self):
        """A web server that answers every request with one status."""
        servers = []

        def start(status):
            class Handler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(status)
                    self.end_headers()

                def log_message(self, *_):
                    pass

            server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            servers.append(server)
            return server.server_port

        yield start
        for server in servers:
            server.shutdown()
            server.server_close()

    def test_works(self, answer):
        mf.probe_login_backend("127.0.0.1", answer(200), timeout=2)

    def test_database_is_down(self, answer):
        with pytest.raises(mf.FailoverError, match="error 501"):
            mf.probe_login_backend("127.0.0.1", answer(501), timeout=2)

    def test_a_mailcow_without_this_page_is_not_broken(self, answer):
        mf.probe_login_backend("127.0.0.1", answer(404), timeout=2)


def test_the_stack_is_never_started_twice_at_once(cfg, monkeypatch, tmp_path):
    active, most = 0, 0

    def compose(*_, **__):
        nonlocal active, most
        active += 1
        most = max(most, active)
        time.sleep(0.05)
        active -= 1

    monkeypatch.setattr(mf, "RUN_DIR", tmp_path / "run")
    monkeypatch.setattr(mf, "compose_model", lambda _: {})
    monkeypatch.setattr(mf, "compose", compose)
    starts = [threading.Thread(target=mf.start_stack, args=(cfg,)) for _ in range(3)]
    for start in starts:
        start.start()
    for start in starts:
        start.join()
    assert most == 1


def test_a_message_cannot_become_part_of_the_command(cfg, monkeypatch):
    calls = []
    monkeypatch.setattr(mf, "run", lambda argv, **_: calls.append(argv))
    command = 'mail -s "${FAILOVER_MESSAGE}" admin@example.org'
    mf.notify(dataclasses.replace(cfg, notify_command=command), "degraded", "$(reboot)")
    [argv] = calls
    assert argv[-3:] == ["/bin/sh", "-c", command]
    assert "--setenv=FAILOVER_MESSAGE=$(reboot)" in argv
    assert "--expand-environment=no" in argv


class TestMoving:
    def test_only_drbd_reactor_starts_mailcow_again(self, cfg, monkeypatch):
        """`evict` would do it too if nobody takes over, but without cleaning up a failure."""
        calls = []
        monkeypatch.setattr(mf, "run", lambda argv, **_: calls.append(argv))
        mf.evict(cfg, wait=True)
        [argv] = calls
        command = argv.index("drbd-reactorctl")
        assert "--keep-masked" in argv[command:]
        unblock = "systemctl unmask --runtime drbd-services@mailcow.target"
        assert f"--property=ExecStopPost={unblock}" in argv[:command]

    @pytest.fixture
    def switch_over(self, cfg, monkeypatch):
        def run(peer, answers):
            answers = iter(answers)
            monkeypatch.setattr(mf, "require_active", lambda _: None)
            monkeypatch.setattr(mf, "evict", lambda *_, **__: None)
            monkeypatch.setattr(mf, "ask_peer", lambda *_: next(answers))
            monkeypatch.setattr(mf.Drbd, "read", lambda _: drbd(peer, role="Secondary"))
            monkeypatch.setattr(time, "sleep", lambda _: None)
            mf.cmd_switchover(cfg, mf.parse_args(["switchover", "--force"]))

        return run

    def test_waits_until_the_other_node_is_healthy(self, switch_over, capsys):
        starting = report("mail-b", stack=stack(state="starting"))
        switch_over(standby(role="Primary"), [starting, starting, report("mail-b", stack=stack())])
        assert "mailcow is up on mail-b" in capsys.readouterr().out

    def test_does_not_wait_for_a_node_that_let_go_again(self, switch_over):
        with pytest.raises(mf.FailoverError, match="mail-b could not take over"):
            switch_over(standby(role="Secondary"), [report("mail-b")])


class TestNetwork:
    """Definitions from `docker compose config` against `docker network inspect`."""

    @pytest.fixture
    def differs(self, monkeypatch):
        def check(*, wants_ipv6, has_ipv6, has):
            actual = {"EnableIPv6": has_ipv6, "IPAM": {"Config": [{"Subnet": s} for s in has]}}
            monkeypatch.setattr(mf, "run", lambda *_, **__: json.dumps([actual]))
            subnets = [{"subnet": IPV4_SUBNET}, {"subnet": IPV6_SUBNET}]
            return mf.network_differs(
                {"name": "mailcow", "enable_ipv6": wants_ipv6, "ipam": {"config": subnets}}
            )

        return check

    def test_same(self, differs):
        assert not differs(wants_ipv6=False, has_ipv6=False, has=[IPV4_SUBNET])
        assert not differs(wants_ipv6=True, has_ipv6=True, has=[IPV4_SUBNET, IPV6_SUBNET])

    def test_ipv6_switched(self, differs):
        assert differs(wants_ipv6=True, has_ipv6=False, has=[IPV4_SUBNET])
        assert differs(wants_ipv6=False, has_ipv6=True, has=[IPV4_SUBNET, IPV6_SUBNET])

    def test_other_subnet(self, differs):
        assert differs(wants_ipv6=False, has_ipv6=False, has=["172.30.1.0/24"])

    def test_not_there_yet(self, monkeypatch):
        def run(*_, **__):
            raise mf.FailoverError("Error response from daemon: network mailcow not found")

        monkeypatch.setattr(mf, "run", run)
        assert not mf.network_differs({"name": "mailcow"})


class TestAddresses:
    @pytest.fixture
    def present(self, monkeypatch, tmp_path):
        """The addresses of a pretend server, as pairs of interface and address."""
        present = {("eth0", "10.0.0.11/24"), ("eth1", "10.1.0.11/24")}

        def run(argv, **_):
            if "show" in argv:
                split = [(name, *cidr.split("/")) for name, cidr in present]
                return json.dumps(
                    [
                        {"ifname": name, "addr_info": [{"local": ip, "prefixlen": int(prefix)}]}
                        for name, ip, prefix in split
                    ]
                )
            action, cidr, _, interface = argv[2:6]
            change = present.add if action == "replace" else present.remove
            change((interface, cidr))
            return ""

        monkeypatch.setattr(mf, "run", run)
        monkeypatch.setattr(mf, "announce", lambda *_: None)
        monkeypatch.setattr(mf, "RUN_DIR", tmp_path)
        monkeypatch.setattr(mf, "ADDRESS_FILE", tmp_path / "addresses")
        return present

    def test_take_and_give_up(self, cfg, present):
        own = set(present)
        mf.take_addresses(cfg)
        assert present == own | {("eth0", "192.0.2.10/24")}
        mf.give_up_addresses(cfg)
        assert present == own

    @pytest.mark.parametrize("next_step", [mf.take_addresses, mf.give_up_addresses])
    @pytest.mark.parametrize(
        "change", [{"vip_addresses": ("192.0.2.20/24",)}, {"vip_interface": "eth1"}]
    )
    def test_nothing_stays_behind_after_a_change(self, cfg, present, change, next_step):
        mf.take_addresses(cfg)
        next_step(dataclasses.replace(cfg, **change))
        assert ("eth0", "192.0.2.10/24") not in present

    def test_giving_up_twice_is_fine(self, cfg, present):
        own = set(present)
        mf.give_up_addresses(cfg)
        mf.give_up_addresses(cfg)
        assert present == own


class TestHoldingClients:
    model = {
        "services": {
            "postfix-mailcow": {"ports": [{"published": "25"}, {"published": "587"}]},
            "mysql-mailcow": {"ports": [{"published": "13306", "host_ip": "127.0.0.1"}]},
            "redis-mailcow": {"ports": None},
            "unbound-mailcow": {},
        }
    }

    def test_only_ports_that_are_open_to_the_outside(self):
        assert mf.client_ports(self.model) == ["25", "587"]

    def test_rules_name_every_port_for_both_kinds_of_address(self, cfg):
        rules = mf.hold_rules(cfg, ["25", "587"])
        assert 'iifname "eth0" ip daddr @held4 tcp dport { 25, 587 }' in rules
        assert 'iifname "eth0" ip6 daddr @held6 tcp dport { 25, 587 }' in rules

    def test_addresses_expire(self, monkeypatch):
        commands = []
        monkeypatch.setattr(mf, "run", lambda argv, **_: commands.append(argv[-1]))
        both = SETTINGS | {"vip_addresses": ["192.0.2.10/24", "2001:db8::10/64"]}
        mf.hold_clients(mf.Config.from_dict(both))
        assert commands[-2:] == [
            "add element inet mailcow-failover held4 { 192.0.2.10 timeout 60s }",
            "add element inet mailcow-failover held6 { 2001:db8::10 timeout 60s }",
        ]


class TestEscalation:
    """Checks run every 10 seconds, repairs after 30 and failovers after 120."""

    @staticmethod
    def play(until, healthy=False, can_fail_over=True):
        escalation = mf.Escalation(repair_after=30, failover_after=120)
        steps = {}
        for now in range(0, until + 1, 10):
            action = escalation.next_action(now, healthy, lambda: can_fail_over)
            if action is not mf.Action.NOTHING:
                steps[now] = action.value
            if action is mf.Action.FAIL_OVER:
                break
        return steps

    def test_healthy(self):
        assert self.play(600, healthy=True) == {}

    def test_short_trouble_is_left_to_docker(self):
        assert self.play(20) == {}

    def test_repair_comes_before_failover(self):
        assert self.play(600) == {30: "repair", 120: "fail over"}

    def test_keeps_repairing_if_a_failover_would_not_help(self):
        steps = self.play(400, can_fail_over=False)
        assert steps == {30: "repair", 120: "repair", 240: "repair", 360: "repair"}

    def test_the_other_node_is_only_asked_when_it_matters(self):
        asked = []
        escalation = mf.Escalation(repair_after=30, failover_after=120)
        for now in range(0, 241, 10):
            escalation.next_action(now, False, lambda now=now: asked.append(now))
        assert asked == [120, 240]

    def test_recovery_starts_the_clock_again(self):
        escalation = mf.Escalation(repair_after=30, failover_after=120)
        for now in range(0, 111, 10):
            escalation.next_action(now, False, lambda: True)
        escalation.next_action(115, True, lambda: True)
        assert escalation.next_action(120, False, lambda: True) is mf.Action.NOTHING


class TestMonitor:
    @pytest.fixture
    def watch(self, cfg, monkeypatch):
        """Let the monitor see some rounds of problems, and return what it did."""

        def play(*rounds, was_healthy=True):
            left, did = list(rounds), []

            def pause(_):
                if not left:
                    raise EOFError

            monkeypatch.setattr(mf, "pause", pause)
            monkeypatch.setattr(mf, "maintenance_reason", lambda _: None)
            monkeypatch.setattr(mf, "check_stack", lambda *_, **__: mf.Health(left.pop(0)))
            monkeypatch.setattr(mf, "report_health", lambda *_: None)
            monkeypatch.setattr(mf, "notify", lambda _, event, __: did.append(event))
            monkeypatch.setattr(mf, "start_stack", lambda _: did.append("repair"))
            monkeypatch.setattr(mf, "compose", lambda _, *command: did.append(command[-2:]))
            with pytest.raises(EOFError):
                mf.monitor(dataclasses.replace(cfg, repair_after=0), was_healthy)
            return did

        return play

    def test_leaves_a_healthy_stack_alone(self, watch):
        assert watch([], [], []) == []

    def test_mail_does_not_wait_after_a_repair(self, watch):
        did = watch([], ["postfix-mailcow has no container"], [], [])
        assert did == ["degraded", "repair", "recovered", ("postqueue", "-f")]

    def test_mail_does_not_wait_after_a_slow_start(self, watch):
        assert watch([], [], was_healthy=False) == ["recovered", ("postqueue", "-f")]

    def test_goes_on_if_the_queue_cannot_be_flushed(self, cfg, monkeypatch, capsys):
        def compose(*_):
            raise mf.FailoverError("no such container")

        monkeypatch.setattr(mf, "compose", compose)
        mf.deliver_waiting_mail(cfg)
        assert "no such container" in capsys.readouterr().out


class TestFailoverWouldHelp:
    @pytest.fixture
    def ask(self, cfg, monkeypatch):
        def answer(peer=None, says=None, failovers=()):
            def ask_peer(*_):
                if says is None:
                    raise mf.FailoverError("connection refused")
                return says

            model = {"services": {"postfix-mailcow": {"ports": [{"published": "25"}]}}}
            monkeypatch.setattr(mf, "compose_model", lambda _: model)
            log = [{"from": node} for node in failovers]
            monkeypatch.setattr(mf, "read_failovers", lambda _: log)
            monkeypatch.setattr(mf.Drbd, "read", classmethod(lambda *_: drbd(peer)))
            monkeypatch.setattr(mf, "ask_peer", ask_peer)
            return mf.failover_would_help(cfg)

        return answer

    def test_healthy_peer(self, ask):
        assert ask(says=report("mail-b"))

    @pytest.mark.parametrize(
        "peer", [standby(connected=False), standby(disk="Inconsistent"), standby(disk="Outdated")]
    )
    def test_peer_without_current_data(self, ask, peer):
        assert not ask(peer, says=report("mail-b"))

    @pytest.mark.parametrize(
        "obstacle",
        [
            {"docker": None},
            {"outside": False},
            {"takeover_problem": "drbd-reactor is not running"},
            {"listening": [["127.0.0.1", "25", "master"]]},
        ],
    )
    def test_peer_that_would_not_do_better(self, ask, obstacle):
        assert not ask(says=report("mail-b", **obstacle))

    def test_no_ssh_does_not_block_a_failover(self, ask):
        assert ask(says=None)

    def test_stops_going_back_and_forth(self, ask):
        assert ask(says=report("mail-b"), failovers=["mail-b"])
        assert not ask(says=report("mail-b"), failovers=["mail-a", "mail-b"])

    def test_leaves_a_broken_node_every_time(self, ask):
        """Somebody may have moved mail back before the cause was gone."""
        assert ask(says=report("mail-b"), failovers=["mail-a"] * 5)


class TestFailoverLog:
    def test_forgets_old_entries_and_survives_garbage(self):
        entries = json.dumps([{"time": 100}, {"time": 4000}])
        assert mf.recent_failovers(entries, now=5000, window=3600) == [{"time": 4000}]
        assert mf.recent_failovers("not json", now=0, window=1) == []

    def test_is_kept_on_the_replicated_disk(self, cfg):
        cfg.mountpoint.mkdir()
        mf.record_failover(cfg, "postfix-mailcow is exited")
        mf.record_failover(cfg, "again")
        assert [entry["reason"] for entry in mf.read_failovers(cfg)] == [
            "postfix-mailcow is exited",
            "again",
        ]
        assert cfg.mountpoint in cfg.failover_log.parents

    def test_a_broken_disk_does_not_prevent_the_failover(self, cfg):
        cfg.mountpoint.write_text("not a directory, so writing below it fails")
        mf.record_failover(cfg, "disk is read-only")


class TestMaintenance:
    @pytest.fixture
    def proc(self, cfg, tmp_path):
        cfg.project_dir.mkdir()

        def add(pid, cwd, *argv):
            entry = tmp_path / "proc" / str(pid)
            entry.mkdir(parents=True)
            (entry / "cmdline").write_bytes(b"\0".join(word.encode() for word in argv) + b"\0")
            (entry / "cwd").symlink_to(cwd)
            return entry.parent

        return add

    def test_notices_a_running_update(self, cfg, proc):
        assert mf.mailcow_script_running(cfg, proc(10, "/", "/usr/sbin/sshd")) is None
        processes = proc(11, cfg.project_dir, "bash", "./update.sh", "--force")
        assert mf.mailcow_script_running(cfg, processes) == "update.sh"

    def test_ignores_the_same_name_elsewhere(self, cfg, proc, tmp_path):
        processes = proc(11, tmp_path, "bash", "./update.sh")
        assert mf.mailcow_script_running(cfg, processes) is None


class TestImages:
    def test_same_tag_different_build(self):
        here = {"mariadb:10.11": "new", "redis:7": "same"}
        there = {"mariadb:10.11": "old", "redis:7": "same"}
        assert mf.outdated_images(here, here, there) == ["mariadb:10.11"]

    def test_images_we_do_not_have_cannot_be_sent(self):
        assert mf.outdated_images(["a:1", "b:1"], {"a:1": "x"}, {}) == ["a:1"]

    def test_only_older_versions_of_our_images_are_deleted(self):
        wanted = ["ghcr.io/mailcow/clamd:1.71", "redis:7"]
        present = [*wanted, "ghcr.io/mailcow/clamd:1.70", "redis:6", "postgres:17"]
        assert mf.superseded_images(wanted, present) == ["ghcr.io/mailcow/clamd:1.70", "redis:6"]

    def test_fingerprint_ignores_the_image_id(self):
        """The same image as each of Docker's two image stores describes it."""
        layers = {"Type": "layers", "Layers": ["sha256:aa", "sha256:bb"]}
        classic = {"Id": "sha256:config", "RepoTags": ["redis:7"], "RootFS": layers}
        containerd = {"Id": "sha256:index", "RepoTags": ["redis:7"], "RootFS": layers}
        assert mf.fingerprints([classic]) == mf.fingerprints([containerd])
        changed = classic | {"RootFS": {"Layers": ["sha256:aa", "sha256:cc"]}}
        assert mf.fingerprints([classic]) != mf.fingerprints([changed])

    def test_untagged_images_have_no_name(self):
        assert mf.fingerprints([{"RepoTags": None, "RootFS": {"Layers": []}}]) == {}

    @pytest.mark.parametrize(
        ("written", "listed"),
        [
            ("mariadb", "mariadb:latest"),
            ("mariadb:10.11", "mariadb:10.11"),
            ("registry:5000/clamd", "registry:5000/clamd:latest"),
            ("ghcr.io/mailcow/clamd:1.4", "ghcr.io/mailcow/clamd:1.4"),
        ],
    )
    def test_reference_names(self, written, listed):
        assert mf.normalise_reference(written) == listed


class TestAnnouncements:
    mac = bytes.fromhex("5255550e3530")

    def test_arp(self):
        frame = mf.gratuitous_arp(self.mac, ipaddress.IPv4Address("192.0.2.10"))
        assert len(frame) == 42
        assert frame[:6] == b"\xff" * 6
        assert frame[6:12] == frame[22:28] == self.mac
        assert frame[12:14] == b"\x08\x06"
        # Sender and target address are both the announced one.
        assert frame[28:32] == frame[38:42] == bytes([192, 0, 2, 10])

    def test_ndp(self):
        address = ipaddress.IPv6Address("2001:db8::10")
        packet = mf.neighbour_advertisement(self.mac, address)
        assert len(packet) == 32
        assert packet[0] == 136
        assert packet[4] == 0x20
        assert packet[8:24] == address.packed
        assert packet[24:26] == b"\x02\x01"
        assert packet[26:] == self.mac


class TestAssessment:
    @pytest.fixture
    def assess(self, cfg):
        def run(state=None, here=None, there=None):
            here = here or report("mail-a", stack=stack())
            return mf.assess(cfg, mf.Overview(state or drbd(), here, there))

        return run

    def test_nothing_to_report(self, assess):
        assert assess(there=report("mail-b")) == []

    def test_only_the_active_node_has_the_address(self, assess):
        without = report("mail-a", stack=stack(), addresses=[])
        found = assess(here=without, there=report("mail-b", addresses=["192.0.2.10/24"]))
        assert [item.text for item in found] == [
            "mail-a does not have the cluster address 192.0.2.10/24",
            "mail-b is not active but has 192.0.2.10/24",
        ]

    def test_a_takeover_is_not_a_missing_address(self, assess):
        here = report("mail-a", stack={}, service="activating", addresses=[])
        [found] = assess(here=here, there=report("mail-b"))
        assert found.text == "mailcow is starting or stopping"
        assert found.severity is mf.Severity.WARNING

    def test_the_disk_alone_is_no_mail_server(self, assess):
        [found] = assess(here=report("mail-a", service="failed"), there=report("mail-b"))
        assert found.text == "mail-a has the disk, but mailcow is not running there"
        assert found.severity is mf.Severity.CRITICAL

    def test_looks_again_if_mailcow_moves_meanwhile(self, cfg, monkeypatch):
        before = drbd()
        after = drbd(standby(role="Primary"), role="Secondary")
        states = iter([before, after, after, after])
        monkeypatch.setattr(mf.Drbd, "read", lambda _: next(states))
        monkeypatch.setattr(mf, "local_report", lambda _: report("mail-a"))
        monkeypatch.setattr(mf, "ask_peer", lambda *_: report("mail-b", stack=stack()))
        view = mf.gather(cfg)
        assert view.drbd == after
        assert mf.assess(cfg, view) == []

    def test_an_old_address_is_not_enough(self, assess):
        here = report("mail-a", stack=stack(), addresses=["192.0.2.99/24"])
        [found] = assess(here=here, there=report("mail-b"))
        assert "does not have the cluster address" in found.text

    def test_the_standby_comes_to_the_same_verdict(self, assess):
        seen_from_standby = drbd(standby(role="Primary"), role="Secondary")
        active = report("mail-b", stack=stack())
        assert assess(seen_from_standby, here=report("mail-a"), there=active) == []

    def test_progress_only_while_a_disk_is_being_filled(self, assess):
        def disk_problems(**changes):
            here = drbd(standby(**changes.pop("there", {})), **changes)
            return [item.text for item in assess(here, there=report("mail-b"))]

        assert disk_problems(there={"disk": "Diskless"}) == ["the disk on mail-b is Diskless"]
        assert disk_problems(disk="Diskless") == ["the disk on mail-a is Diskless"]
        assert disk_problems(disk="Inconsistent", there={"synced": 40.0}) == [
            "the disk on mail-a is Inconsistent (40.0% in sync)"
        ]

    def test_no_active_node(self, assess):
        found = assess(drbd(role="Secondary"), here=report("mail-a"), there=report("mail-b"))
        assert [item.text for item in found] == ["no node is active, mail is down"]

    def test_quorum_was_switched_off_in_an_emergency(self, assess):
        [found] = assess(there=report("mail-b", quorum="off"))
        assert "quorum is switched off on mail-b" in found.text

    @pytest.mark.parametrize(
        ("changes", "text"),
        [
            ({"state": drbd(standby(connected=False))}, "no second copy"),
            ({"state": drbd(standby(disk="Inconsistent", synced=40.0))}, "40.0% in sync"),
            ({"there": report("mail-b", docker=None)}, "Docker is not running on mail-b"),
            (
                {"there": report("mail-b", takeover_problem="drbd-reactor is not running")},
                "mail-b: drbd-reactor is not running",
            ),
            ({"there": report("mail-b", outside=False)}, "mail-b cannot reach"),
            (
                {"here": report("mail-a", stack=stack(unreplicated=["new-vol-1"]))},
                "new-vol-1 is not on the replicated disk",
            ),
        ],
    )
    def test_critical_and_a_reason_not_to_move(self, assess, changes, text):
        worst = assess(**({"there": report("mail-b")} | changes))[0]
        assert worst.severity is mf.Severity.CRITICAL
        assert text in worst.text
        assert worst.blocks_move

    @pytest.mark.parametrize(
        ("changes", "text"),
        [
            ({"state": drbd(disk="Diskless")}, "disk on mail-a is Diskless"),
            (
                {
                    "here": report(
                        "mail-a", stack=stack(state="unhealthy", critical=["nginx is exited"])
                    )
                },
                "nginx is exited",
            ),
        ],
    )
    def test_trouble_on_this_node_is_a_reason_to_move(self, assess, changes, text):
        found = assess(there=report("mail-b"), **changes)
        assert found[0].severity is mf.Severity.CRITICAL
        assert text in found[0].text
        assert not any(item.blocks_move for item in found)

    @pytest.mark.parametrize(
        ("changes", "text"),
        [
            ({"there": None}, "cannot reach mail-b over SSH"),
            ({"there": report("mail-b", docker="28.0.0")}, "mail-a has 29.10.2, mail-b has 28.0.0"),
            ({"there": report("mail-b", version="0.1.0-22222222")}, "tool versions differ"),
            ({"there": report("mail-b", maintenance="testing")}, "maintenance on mail-b: testing"),
        ],
    )
    def test_warnings(self, assess, changes, text):
        found = assess(**({"there": report("mail-b")} | changes))
        assert [item.severity.name for item in found] == ["WARNING"]
        assert text in found[0].text

    @pytest.mark.parametrize(
        ("trouble", "text"),
        [
            ({"docker": None}, "Docker is not running on mail-b"),
            ({"outside": False}, "mail-b cannot reach"),
            ({"takeover_problem": "drbd-reactor is not running"}, "drbd-reactor is not running"),
            ({"kernel_problem": "kernel 6.8.0 has no DRBD 9 module"}, "kernel 6.8.0"),
            ({"listening": [["127.0.0.1", "25", "master"]]}, "use its ports: 25 (master)"),
            ({"images": {"mariadb:10.11": "old", "redis:7": "x"}}, "lacks 1 current images"),
            ({"unconnected": ["witness"]}, "mail-b is not connected to tie-breaker witness"),
        ],
    )
    def test_both_servers_know_what_is_wrong_with_the_standby(self, assess, trouble, text):
        images = {"mariadb:10.11": "new", "redis:7": "x"}
        needs = {"ports": [["", "25"]], "images": images}
        active = report("mail-a", stack=stack(), images=images, needs=needs)
        idle = report("mail-b", **({"images": images} | trouble))
        [found] = assess(here=active, there=idle)
        assert text in found.text
        assert assess(drbd(standby(role="Primary"), role="Secondary"), here=idle, there=active) == [
            found
        ]

    def test_mailcow_does_not_get_in_its_own_way(self, assess):
        """In a split brain it runs on both servers."""
        runs = {
            "stack": stack(),
            "needs": {"ports": [["", "25"]], "images": {}},
            "listening": [["0.0.0.0", "25", "dockerd"]],
        }
        apart = drbd(standby(connected=False, role="Unknown"))
        found = assess(apart, here=report("mail-a", **runs), there=report("mail-b", **runs))
        assert [item.text for item in found] == [
            "mail-b is not connected, there is no second copy of new mail",
            "mail-b is not active but has 192.0.2.10/24",
        ]

    @pytest.mark.parametrize(
        ("here", "there", "text"),
        [
            (True, True, None),
            (False, False, "tie-breaker witness is not connected, the next failure stops mail"),
            (True, False, "mail-b is not connected to tie-breaker witness, so it cannot run "
                          "mailcow without mail-a"),
            (False, True, "mail-a is not connected to tie-breaker witness, so it cannot run "
                          "mailcow without mail-b"),
        ],
    )  # fmt: skip
    def test_both_need_the_tie_breaker(self, assess, here, there, text):
        """The connection that a failover needs is one the active node does not see."""
        found = assess(
            here=report("mail-a", stack=stack(), unconnected=[] if here else ["witness"]),
            there=report("mail-b", unconnected=[] if there else ["witness"]),
        )
        assert [item.text for item in found] == ([text] if text else [])
        assert all(item.severity is mf.Severity.WARNING for item in found)

    def test_worst_comes_first(self, assess):
        found = assess(there=report("mail-b", docker=None, maintenance="testing"))
        assert [item.severity.name for item in found] == ["CRITICAL", "WARNING"]


class TestPorts:
    def test_reads_what_ss_prints(self, monkeypatch):
        """Taken from a standby on which somebody had installed mailutils."""
        output = """\
LISTEN 0      100          0.0.0.0:25 0.0.0.0:* users:(("master",pid=4765,fd=13))
LISTEN 0      4096         0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=2031),("systemd",pid=1,fd=9))
LISTEN 0      4096   127.0.0.53%lo:53 0.0.0.0:* users:(("systemd-resolve",pid=466,fd=17))
LISTEN 0      100             [::]:25    [::]:* users:(("master",pid=4765,fd=14))
LISTEN 0      4096               *:80       *:*
"""
        monkeypatch.setattr(mf, "run", lambda *_, **__: output)
        assert mf.listening_programs() == [
            ("0.0.0.0", "25", "master"),
            ("0.0.0.0", "22", "sshd"),
            ("127.0.0.53%lo", "53", "systemd-resolve"),
            ("::", "25", "master"),
            ("*", "80", "unknown"),
        ]

    @pytest.mark.parametrize(
        ("wanted", "taken", "conflicts"),
        [
            (("", "25"), ("127.0.0.1", "25", "master"), ["25 (master)"]),
            (("192.0.2.10", "80"), ("*", "80", "nginx"), ["80 (nginx)"]),
            (("192.0.2.10", "80"), ("192.0.2.11", "80", "nginx"), []),
            (("", "25"), ("0.0.0.0", "22", "sshd"), []),
        ],
    )
    def test_same_port_and_overlapping_address(self, wanted, taken, conflicts):
        assert mf.port_conflicts([wanted], [taken]) == conflicts

    def test_names_every_port_once(self):
        wanted = [("", "110"), ("", "25"), ("127.0.0.1", "13306")]
        taken = [("0.0.0.0", "110", "x"), ("0.0.0.0", "25", "master"), ("::", "25", "master")]
        assert mf.port_conflicts(wanted, taken) == ["25 (master)", "110 (x)"]


class TestTakeoverProblem:
    @pytest.fixture
    def problem(self, cfg, monkeypatch, tmp_path):
        """What is said if systemd answers this, and if drbd-reactor has these files."""
        config, generated = tmp_path / "mailcow.toml", tmp_path / "reactor.conf"

        def run(state="active", load="loaded", files=(config, generated)):
            for path in files:
                path.touch()
            answers = {"ActiveState": state, "LoadState": load}
            monkeypatch.setattr(
                mf, "run", lambda argv, **_: answers[argv[3].removeprefix("--property=")] + "\n"
            )
            monkeypatch.setattr(mf, "reactor_files", lambda _: (config, generated))
            return mf.takeover_problem(cfg)

        run.config = config
        return run

    def test_none(self, problem):
        assert problem() is None

    def test_reasons(self, problem):
        assert problem(files=()) == "drbd-reactor has no config for mailcow"
        assert "has not read its config" in problem(files=(problem.config,))
        assert problem(state="inactive") == "drbd-reactor is not running"
        assert "still blocked" in problem(load="masked")


class TestNextKernel:
    @pytest.fixture
    def problem(self, monkeypatch, tmp_path):
        """What is said about these files in /boot, if one kernel has no DRBD 9."""

        def run(files, without):
            def modinfo(argv, **_):
                if argv[2] == without:
                    raise mf.FailoverError("modinfo: ERROR: Module drbd not found.")
                return "9.3.4\n"

            for name in files:
                (tmp_path / name).touch()
            monkeypatch.setattr(mf, "BOOT_DIR", tmp_path)
            monkeypatch.setattr(mf, "run", modinfo)
            return mf.next_kernel_problem()

        return run

    def test_the_highest_version_is_next(self, problem):
        files = ["vmlinuz-6.8.0-99-generic", "vmlinuz-6.8.0-106-generic", "initrd.img-6.8.0-107"]
        assert problem(files, without="6.8.0-99-generic") is None
        assert "6.8.0-106-generic has no DRBD 9" in problem(files, without="6.8.0-106-generic")

    def test_needs_no_link_to_the_newest_kernel(self, problem):
        """It is optional, and /boot itself may be missing after a crash."""
        assert problem([], without="vmlinuz") is None


def test_status_table(cfg):
    here = report("mail-a", stack=stack(since=time.time() - 7500))
    view = mf.Overview(drbd(), here, report("mail-b"))
    lines = mf.render_status(cfg, view, []).splitlines()
    assert lines[0].split() == [
        "mail-a",
        "active",
        "UpToDate",
        "mailcow",
        "healthy",
        "for",
        "2",
        "h",
    ]
    assert lines[1].split() == ["mail-b", "standby", "UpToDate", "ready"]
    assert lines[2].split() == ["witness", "tie-breaker", "-", "connected"]
    assert lines[-1].startswith("ok")


@pytest.mark.parametrize(
    ("seconds", "words"),
    [
        (-0.7, "0 s"),
        (42.3, "42 s"),
        (119, "119 s"),
        (120, "2 min"),
        (7199, "119 min"),
        (7200, "2 h"),
        (3 * 86400, "3 d"),
    ],
)
def test_age_in_the_status_table(seconds, words):
    assert mf.describe_age(seconds) == words


def test_status_does_not_call_an_idle_active_node_ready(cfg):
    view = mf.Overview(drbd(), report("mail-a"), report("mail-b"))
    lines = mf.render_status(cfg, view, []).splitlines()
    assert lines[0].endswith("mailcow is not running")
    assert lines[1].endswith("ready")


def test_a_failed_command_shows_its_last_line():
    with pytest.raises(mf.FailoverError, match="failed: the reason"):
        mf.run(["sh", "-c", "echo noise >&2; echo the reason >&2; exit 3"])


def test_compose_sees_the_path_as_the_operator_types_it(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    assert mf.run(["sh", "-c", "echo $PWD"], cwd=link).strip() == os.fspath(link)


def test_the_ssh_key_cannot_do_more_than_the_sudo_rules_allow():
    """The verbs are listed in the tool and in the role. They have to match."""
    role = Path(__file__).parents[2] / "roles/failover/tasks/peer.yml"
    rules = role.read_text()
    for verb in mf.PEER_VERBS:
        assert f"/usr/local/sbin/mailcow-failover peer {verb}" in rules
    assert rules.count("mailcow-failover peer ") == len(mf.PEER_VERBS) + 1


class TestArguments:
    def test_update_hands_on_all_arguments(self):
        args = mf.parse_args(["update", "--force", "--skip-ping-check"])
        assert args.arguments == ["--force", "--skip-ping-check"]
        assert mf.parse_args(["update"]).arguments == []

    def test_other_commands_refuse_unknown_arguments(self, capsys):
        with pytest.raises(SystemExit):
            mf.parse_args(["switchover", "--froce"])
        assert "--froce" in capsys.readouterr().err

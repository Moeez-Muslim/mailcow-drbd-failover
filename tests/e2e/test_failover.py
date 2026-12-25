"""Break the cluster in every way we can think of while someone sends mail.

The `mail` fixture sends and reads mail during each test. Afterwards it checks
that no accepted message got lost, and that the cluster has healed.
"""

import shlex
import time

import pytest

CONTAINERS = "docker ps --all --quiet --filter label=com.docker.compose.project=mailcowdockerized"
CRASH = "echo b > /proc/sysrq-trigger"
MAILDIR = "/srv/mailcow/volumes/vmail-vol-1/e2e.example/user/Maildir"


@pytest.fixture
def pair(cluster, mail):
    """The active node and the standby, with mail flowing."""
    active = cluster.active()
    return active, cluster.other(active)


@pytest.fixture
def unplug():
    """Cut a node off from everything except the connection that controls it."""
    cut_off = []

    def cut(node):
        # `mac` belongs to the machine or router our own SSH connection uses.
        node.run(
            """
            peer=$(ss --no-header --tcp --numeric state established '( sport = :22 )' |
                awk '{print $4}' | sed 's/:[0-9]*$//; s/[][]//g; s/^::ffff://' | tail -1)
            route=$(ip route get "$peer")
            hop=$(sed -n 's/.* via \\([^ ]*\\).*/\\1/p' <<< "$route"); hop=${hop:-$peer}
            dev=$(sed -n 's/.* dev \\([^ ]*\\).*/\\1/p' <<< "$route" | head -1)
            mac=$(ip neigh show "$hop" dev "$dev" | sed -n 's/.*lladdr \\([^ ]*\\).*/\\1/p')
            [ -n "$mac" ] || { echo "no neighbour entry for $hop on $dev" >&2; exit 1; }
            nft -f - <<RULES
            table netdev unplugged {
              chain in {
                type filter hook ingress device $dev priority -500; policy drop;
                ether saddr $mac accept
              }
              chain out {
                type filter hook egress device $dev priority -500; policy drop;
                ether daddr $mac accept
              }
            }
RULES
            """
        )
        cut_off.append(node)

    def plug_in():
        while cut_off:
            cut_off.pop().run("nft delete table netdev unplugged")

    cut.undo = plug_in
    yield cut
    plug_in()


def has_address(cluster, node):
    return cluster.address in node.run("ip -oneline address show").replace("/", " ").split()


def test_switchover(cluster, mail, pair):
    """Planned switchover."""
    old, new = pair
    old.run("mailcow-failover switchover", timeout=300)
    cluster.wait_until_active(new)
    assert not has_address(cluster, old)
    assert old.run(CONTAINERS) == ""
    assert mail.finish()["smtp_outage"] < 60


def test_power_loss(cluster, mail, pair):
    """Active server loses power."""
    old, new = pair
    # Messages have been accepted, but not delivered yet.
    waiting = old.run(
        """
        dovecot=$(docker inspect --format '{{.State.Pid}}' mailcowdockerized-dovecot-mailcow-1)
        nsenter --target "$dovecot" --net nft '
            add table ip e2e
            add chain ip e2e in { type filter hook input priority 0; }
            add rule ip e2e in tcp dport 24 drop'
        sleep 5
        docker exec mailcowdockerized-postfix-mailcow-1 postqueue -j | wc -l
        """
    )
    assert int(waiting) > 5
    # And one was being delivered, so the mailbox is locked by a process in a
    # container that will never come back.
    old.detach(f"echo 812:0123456789ab > {MAILDIR}/dovecot-uidlist.lock; sync; {CRASH}")
    cluster.wait_until_active(new)
    assert mail.finish()["smtp_outage"] < 90
    # It comes back as the standby, without the containers it had before.
    cluster.wait_until_redundant()
    assert cluster.active() is new
    assert old.run(CONTAINERS) == ""


def test_network_loss(cluster, mail, pair, unplug):
    """Active server loses its network."""
    old, new = pair
    unplug(old)
    cluster.wait_until_active(new)
    # Nobody can tell the old node, it has to find out and stop by itself.
    cluster.wait_for(lambda: not has_address(cluster, old), f"{old} giving up the address", 90)
    cluster.wait_for(lambda: old.run(CONTAINERS) == "", f"{old} stopping its containers", 90)
    unplug.undo()
    assert mail.finish()["smtp_outage"] < 90
    cluster.wait_until_redundant()
    assert cluster.active() is new


def test_reboot(cluster, mail, pair):
    """Active server is rebooted."""
    old, new = pair
    old.detach("systemctl reboot")
    cluster.wait_until_active(new)
    assert mail.finish()["smtp_outage"] < 90


def test_docker_failure(cluster, mail, pair):
    """Docker stops working on the active server."""
    old, new = pair
    units = "docker.service docker.socket"
    old.run(f"systemctl mask --runtime {units}; systemctl stop {units}", timeout=120)
    try:
        # Longer than the others: repairs are tried before the failover.
        cluster.wait_until_active(new, timeout=300)
    finally:
        old.run(f"systemctl unmask --runtime {units}; systemctl start {units}", timeout=120)


def test_container_failure(cluster, mail, pair):
    """Postfix container disappears."""
    active, _ = pair
    # Without its queue managers Postfix still accepts messages, but does not deliver
    # them. The new container finds them in the queue and must not let them wait.
    active.run("pkill --signal STOP --exact qmgr")
    time.sleep(8)
    active.run("docker rm --force mailcowdockerized-postfix-mailcow-1")
    cluster.wait_for(
        lambda: active.run("docker ps --quiet --filter name=postfix-mailcow"),
        "the repair of Postfix",
        120,
    )
    assert cluster.active() is active
    assert mail.finish()["smtp_outage"] < 90


def test_monitor_crash(cluster, mail, pair):
    """Our own service crashes."""
    active, _ = pair
    before = active.boot_id()
    # Somebody left a shell open in mailcow's directory. This keeps the disk busy,
    # and a node that cannot release its disk has to reboot.
    active.run("cd /opt/mailcow-dockerized && systemd-run --collect --same-dir sleep 600")
    refusal = active.run("mailcow-failover switchover 2>&1", check=False)
    assert "sleep (pid" in refusal
    active.run("systemctl kill --signal=KILL --kill-whom=main mailcow-failover.service")
    cluster.wait_for(
        lambda: not active.run("pgrep --exact sleep --full 'sleep 600'", check=False),
        "the end of the forgotten shell",
        60,
    )
    cluster.wait_for(cluster.active, "a node taking over", 60)
    cluster.wait_until_active(cluster.active())
    assert mail.finish()["smtp_outage"] < 60
    assert active.boot_id() == before, "it had to reboot"


def test_disk_failure(cluster, mail, pair):
    """Disk of the active server fails."""
    active, standby = pair
    active.run("drbdadm detach --force mailcow")
    status = active.status()
    assert status["drbd"]["disk"] == "Diskless"
    assert [item["severity"] for item in status["findings"]] == ["critical"]
    assert mail.finish()["smtp_outage"] < 15
    assert cluster.active() is active, "it should keep working through the other node's disk"
    active.run("drbdadm attach mailcow")


def test_standby_loss(cluster, mail, pair):
    """Standby crashes."""
    active, standby = pair
    # A virtual machine can reboot in less time than one check takes. After a kernel
    # panic it waits first, here for long enough that nobody can miss it.
    standby.detach("sysctl --write kernel.panic=45; echo c > /proc/sysrq-trigger")
    cluster.wait_for(
        lambda: "is not connected" in active.run("mailcow-failover check", check=False),
        "an alarm about the missing standby",
        40,
    )
    assert mail.finish()["smtp_outage"] < 20
    assert cluster.active() is active


def test_witness_loss(cluster, mail, pair):
    """Tie-breaker is gone."""
    active, _ = pair
    cluster.witness.run("drbdadm down mailcow")
    try:
        cluster.wait_for(
            lambda: "tie-breaker" in active.run("mailcow-failover check", check=False),
            "a warning about the missing tie-breaker",
            60,
        )
        assert mail.finish()["smtp_outage"] < 15
        assert cluster.active() is active
    finally:
        cluster.witness.run("drbdadm up mailcow")


def test_address_loss(cluster, mail, pair):
    """Cluster address is removed."""
    active, _ = pair
    active.run(
        f"ip address del {cluster.vars['mailcow_vip']} dev {cluster.vars['mailcow_vip_interface']}"
    )
    cluster.wait_for(lambda: has_address(cluster, active), "the address coming back", 10)
    assert mail.finish()["smtp_outage"] < 15


def test_total_power_loss(cluster, mail, pair):
    """Both mail servers lose power."""
    before = [node.boot_id() for node in pair]
    for node in pair:
        node.detach(CRASH)
    cluster.wait_for(
        lambda: all(
            node.boot_id() not in ("", old) for node, old in zip(pair, before, strict=True)
        ),
        "both servers booting",
        120,
    )
    cluster.wait_for(cluster.active, "one server taking over", 120)
    cluster.wait_until_active(cluster.active())
    mail.finish(settle=10)


def test_failed_switchover(cluster):
    """Neither server can start mailcow. When they can again, nobody has to help."""
    cluster.wait_until_redundant()
    old = cluster.active()
    obstacle = "/run/systemd/system/mailcow-failover.service.d/e2e.conf"
    for node in cluster.mail_nodes:
        node.run(
            f"printf '[Service]\\nExecStartPre=false\\n' > {obstacle}; systemctl daemon-reload"
        )
    try:
        complaint = old.run("mailcow-failover switchover 2>&1", check=False, timeout=300)
        assert "could not take over" in complaint
    finally:
        for node in cluster.mail_nodes:
            node.run(f"rm {obstacle}; systemctl daemon-reload")
    cluster.wait_until_redundant(timeout=120)


def test_taken_port(cluster):
    """Installing mailutils on the standby is enough to have a second mail server there."""
    cluster.wait_until_redundant()
    active = cluster.active()
    cluster.other(active).run(
        "systemd-run --collect --unit=e2e-port python3 -m http.server 25; sleep 1"
    )
    try:
        for node in cluster.mail_nodes:
            assert "25 (python3)" in node.run("mailcow-failover check", check=False)
        assert "25 (python3)" in active.run("mailcow-failover switchover 2>&1", check=False)
        assert cluster.active() is active
    finally:
        cluster.other(active).run("systemctl stop e2e-port")


def test_interrupted_answer(cluster):
    """A server that dies while it answers the other one does not hold up the check."""
    cluster.wait_until_redundant()
    active = cluster.active()
    standby = cluster.other(active)
    active.run(
        f"""
        nft 'add table ip e2e; add chain ip e2e out {{ type filter hook output priority 0; }}'
        systemd-run --collect bash -c '
            until pgrep --full "mailcow-failover [p]eer report"; do sleep 0.02; done
            nft add rule ip e2e out ip daddr {standby.vars["drbd_address"]} tcp sport 22 drop'
        """
    )
    try:
        begun = time.monotonic()
        assert "over SSH" in standby.run("mailcow-failover check", check=False)
        assert time.monotonic() - begun < 20
    finally:
        active.run("nft delete table ip e2e")


@pytest.mark.parametrize("address", ["192.0.2.10/24", "2001:db8::10/64"])
def test_neighbours_learn_the_new_place(cluster, address):
    """Three network namespaces play the old server, the new one and their router.

    The lab's own network drops IPv6 multicast, so the other tests cannot show this.
    Without the announcement, the router took about 40 seconds to find the new server.
    """
    script = """
        set -e
        trap 'for name in router old new; do ip netns delete e2e-$name; done' EXIT
        for name in router old new; do ip netns add e2e-$name; done
        ip -n e2e-router link add switch type bridge
        ip -n e2e-router link set switch up
        ip -n e2e-router address add 192.0.2.1/24 dev switch
        ip -n e2e-router address add 2001:db8::1/64 dev switch nodad
        for name in old new; do
            ip -n e2e-router link add $name type veth peer name eth0 netns e2e-$name
            ip -n e2e-router link set $name master switch up
            ip netns exec e2e-$name sysctl --quiet net.ipv6.conf.eth0.accept_dad=0
            ip -n e2e-$name link set eth0 up
        done
        take() {
            code='import runpy, sys
runpy.run_path("/usr/local/sbin/mailcow-failover")["add_address"]("eth0", sys.argv[1])'
            ip netns exec e2e-$1 python3 -c "$code" $address
        }
        take old
        ip netns exec e2e-router ping -c 1 -W 1 ${address%/*}
        ip -n e2e-old link set eth0 down
        take new
        ip netns exec e2e-router ping -c 1 -W 1 ${address%/*}
    """
    cluster.mail_nodes[0].run(f"address={address}\n{script}")


def test_outgoing_connections_come_from_the_cluster_address(cluster, mailbox):
    """Other mail servers check the PTR record of this address."""
    listener = (
        "import socket; server = socket.create_server(('', 2525)); server.settimeout(30); "
        "print('from', server.accept()[1][0])"
    )
    cluster.witness.run(
        "systemctl reset-failed e2e-listener 2>/dev/null; "
        f"systemd-run --unit=e2e-listener --collect --remain-after-exit "
        f"python3 -c {shlex.quote(listener)}; sleep 1"
    )
    target = cluster.witness.vars["drbd_address"]
    cluster.active().run(
        f"docker exec mailcowdockerized-postfix-mailcow-1 bash -c 'exec 3<>/dev/tcp/{target}/2525'"
    )
    log = cluster.witness.run(
        "sleep 1; journalctl --unit=e2e-listener -o cat; systemctl stop e2e-listener"
    )
    assert f"from {cluster.address}\n" in log

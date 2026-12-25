"""Access to a running cluster for the failover tests.

    pytest tests/e2e --inventory lab/hosts.yml

The tests crash, isolate and break the servers in that inventory. Only use them
on machines you can afford to lose.
"""

import contextlib
import json
import shlex
import subprocess
import time
from pathlib import Path

import pytest

MAIL_CLIENT = Path(__file__).with_name("mailclient.py")
DOMAIN = "e2e.example"
PASSWORD = "correct-Horse-7-battery"

RESULTS = []


def pytest_addoption(parser):
    parser.addoption(
        "--inventory",
        required=True,
        help="Ansible inventory of the test cluster. Templates in its values are not evaluated.",
    )


class Node:
    def __init__(self, inventory_name, hostvars):
        self.inventory_name = self.name = inventory_name
        self.vars = hostvars
        options = [
            option
            for name in ("ansible_ssh_common_args", "ansible_ssh_extra_args")
            for option in shlex.split(hostvars.get(name, ""))
        ]
        if "ansible_port" in hostvars:
            options += ["-p", str(hostvars["ansible_port"])]
        if "ansible_ssh_private_key_file" in hostvars:
            options += ["-i", hostvars["ansible_ssh_private_key_file"]]
        user = f"{hostvars['ansible_user']}@" if "ansible_user" in hostvars else ""
        address = hostvars.get("ansible_host", inventory_name)
        self.ssh = [
            "ssh", *options, "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", f"{user}{address}",
        ]  # fmt: skip
        self.name = self.run("uname -n").strip()

    def __repr__(self):
        return self.name

    def run(self, script, check=True, timeout=60, **options):
        """Run a shell script as root and return what it prints."""
        command = [*self.ssh, f"sudo bash -c {shlex.quote(script)}"]
        done = subprocess.run(
            command, capture_output=True, text=True, timeout=timeout, check=False, **options
        )
        if check and done.returncode != 0:
            pytest.fail(f"{self.name}: {script!r} failed: {done.stderr or done.stdout}")
        return done.stdout

    def detach(self, script, delay=1):
        """Run a script that cuts off or stops the node, after we have hung up."""
        self.run(f"systemd-run --collect --on-active={delay} bash -c {shlex.quote(script)}")

    def status(self):
        with contextlib.suppress(subprocess.TimeoutExpired, ValueError):
            return json.loads(self.run("mailcow-failover status --json", check=False, timeout=30))
        return None

    def boot_id(self):
        with contextlib.suppress(subprocess.TimeoutExpired):
            return self.run("cat /proc/sys/kernel/random/boot_id", check=False, timeout=8).strip()
        return ""


class Cluster:
    def __init__(self, inventory):
        listing = subprocess.run(
            ["ansible-inventory", "--inventory", inventory, "--list"],
            capture_output=True, text=True, check=True,
        )  # fmt: skip
        data = json.loads(listing.stdout)
        hostvars = data["_meta"]["hostvars"]
        self.mail_nodes = [Node(name, hostvars[name]) for name in data["mail_nodes"]["hosts"]]
        [self.witness] = [Node(name, hostvars[name]) for name in data["witness"]["hosts"]]
        self.vars = hostvars[self.mail_nodes[0].inventory_name]
        self.address = self.vars["mailcow_vip"].partition("/")[0]

    def other(self, node):
        return next(other for other in self.mail_nodes if other is not node)

    def active(self):
        for node in self.mail_nodes:
            status = node.status()
            if status and status["drbd"]["role"] == "Primary":
                return node
        return None

    @staticmethod
    def wait_for(condition, what, timeout):
        begun = time.monotonic()
        while time.monotonic() - begun < timeout:
            if condition():
                return time.monotonic() - begun
            time.sleep(1)
        return pytest.fail(f"{what} did not happen within {timeout} seconds")

    def wait_until_active(self, node, timeout=120):
        def active():
            status = node.status()
            return (
                status is not None
                and status["drbd"]["role"] == "Primary"
                and status["here"]["stack"].get("state") == "healthy"
            )

        self.wait_for(active, f"mailcow on {node}", timeout)

    def wait_until_redundant(self, timeout=240):
        """Wait until both nodes agree that nothing is wrong."""

        def fine():
            views = [node.status() for node in self.mail_nodes]
            return all(view is not None and not view["findings"] for view in views)

        try:
            self.wait_for(fine, "full redundancy", timeout)
        except pytest.fail.Exception:
            views = [node.run("mailcow-failover status", check=False) for node in self.mail_nodes]
            pytest.fail("the cluster is not healthy:\n\n" + "\n".join(views))


class Mail:
    """The mail client on the witness."""

    def __init__(self, cluster):
        self.cluster = cluster
        self.user = f"user@{DOMAIN}"
        self.process = None
        self.result = None

    def api(self, path, **fields):
        key = self.cluster.vars["mailcow_conf"]["API_KEY"]
        url = f"https://{self.cluster.address}/api/v1/{path}"
        return self.cluster.witness.run(
            f"curl --silent --show-error --fail --insecure --max-time 60 -H 'X-API-Key: {key}' "
            f"-H 'Content-Type: application/json' -d {shlex.quote(json.dumps(fields))} {url}",
            timeout=90,
        )

    def prepare(self):
        self.cluster.witness.run(
            "cat > /usr/local/lib/mailclient.py", input=MAIL_CLIENT.read_text()
        )
        self.api(
            "add/domain", domain=DOMAIN, active=1, aliases=10, mailboxes=10, defquota=512,
            maxquota=1024, quota=2048, backupmx=0, relay_all_recipients=0, restart_sogo=0,
        )  # fmt: skip
        self.api(
            "add/mailbox", local_part="user", domain=DOMAIN, name="Test", password=PASSWORD,
            password2=PASSWORD, quota=512, active=1, force_pw_update=0,
        )  # fmt: skip

    def start(self):
        script = shlex.join(
            [
                "python3", "/usr/local/lib/mailclient.py", "--host", self.cluster.address,
                "--user", self.user, "--password", PASSWORD,
            ]
        )  # fmt: skip
        self.process = subprocess.Popen(
            [*self.cluster.witness.ssh, script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(4)

    def finish(self, settle=3):
        """Stop sending, wait for the last deliveries and return the comparison."""
        if self.result is None:
            time.sleep(settle)
            output, errors = self.process.communicate(timeout=200)
            if self.process.returncode != 0:
                pytest.fail(f"the mail client failed: {errors}")
            self.result = json.loads(output)
        return self.result


@pytest.fixture(scope="session")
def cluster(request):
    return Cluster(request.config.getoption("--inventory"))


@pytest.fixture(scope="session")
def mailbox(cluster):
    cluster.wait_until_redundant()
    Mail(cluster).prepare()


@pytest.fixture
def mail(request, cluster, mailbox):
    """A client that sends mail during the whole test. Nothing may get lost."""
    cluster.wait_until_redundant()
    client = Mail(cluster)
    client.start()
    yield client
    result = client.finish()
    RESULTS.append((request.node.function.__doc__.splitlines()[0].rstrip("."), result))
    details = json.dumps(result, indent=2)
    assert result["accepted"] > 10, details
    assert result["lost"] == [], details
    assert result["recovered"], details
    assert result["drain_seconds"] < 30, f"messages got stuck in the queue: {details}"
    # Waiting is fine. Being told that the password is wrong is not.
    assert "authentication" not in str([result["smtp_errors"], result["imap_errors"]]), details
    cluster.wait_until_redundant()


def pytest_terminal_summary(terminalreporter):
    if not RESULTS:
        return
    terminalreporter.section("what a mail user noticed")
    rows = [("Event", "No sending for", "No reading for", "Accepted", "Lost")]
    rows += [
        (
            title,
            f"{result['smtp_outage']:.0f} s",
            f"{result['imap_outage']:.0f} s",
            str(result["accepted"]),
            str(len(result["lost"])),
        )
        for title, result in RESULTS
    ]
    rows.insert(1, tuple("---" for _ in rows[0]))
    for row in rows:
        terminalreporter.write_line("| " + " | ".join(row) + " |")

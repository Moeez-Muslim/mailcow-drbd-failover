# Lab

Three virtual machines on your own computer, set up exactly like real servers.
Break them as often as you like.

You need macOS or Linux with [Lima 2](https://lima-vm.io), 7 GB of free memory
and 25 GB of disk space, and `ansible-core` 2.16 or later. Run everything from the
top of this repository.

```sh
lab/lab.sh up
ansible-playbook -i lab/hosts.yml site.yml
```

## Look around

```sh
limactl shell --workdir / mailcow-a sudo mailcow-failover status
```

The cluster address only exists inside the lab. To open mailcow in a browser,
forward a port through the witness and go to <https://localhost:8443>:

```sh
ssh -F lab/ssh.config -N -L 8443:192.168.104.100:443 lima-mailcow-witness
```

## Break it

Open two terminals next to each other. In the first, somebody sends and reads mail
all the time, and you see every second what gets through. Ctrl-C ends it and compares
what was accepted with what is in the mailbox.

```sh
lab/lab.sh mail
```

In the second, watch the cluster from the server that you will not break:

```sh
limactl shell --workdir / mailcow-b sudo watch mailcow-failover status
```

Then choose:

| What | How |
| --- | --- |
| Pull the plug | `limactl stop --force mailcow-a` |
| Plug it back in | `limactl start mailcow-a` |
| Move mailcow on purpose | `limactl shell --workdir / mailcow-a sudo mailcow-failover switchover` |

Wait a minute after the installation before you pull the plug. Until then some of the
new files are only in memory, and the server would come back without them.

## Run the tests

They send and read mail without pause while they cut the power, unplug the
network and so on. In the end they compare what the server accepted with what is
in the mailbox. Each test waits until the cluster has healed, so all of them
together take about 20 minutes.

```sh
pip install -r requirements-dev.txt
pytest tests/e2e --inventory lab/hosts.yml
pytest tests/e2e --inventory lab/hosts.yml -k test_power_loss     # just one
```

## Clean up

```sh
lab/lab.sh down
```

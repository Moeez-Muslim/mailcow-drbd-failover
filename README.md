<p align="center">
  <img src="docs/images/banner.svg" width="840" alt="mailcow-drbd-failover: when the mail server dies, the other one takes over">
</p>

<p align="center">
  <a href="https://github.com/Moeez-Muslim/mailcow-drbd-failover/actions/workflows/ci.yml"><img src="https://github.com/Moeez-Muslim/mailcow-drbd-failover/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/Moeez-Muslim/mailcow-drbd-failover/actions/workflows/failover.yml"><img src="https://github.com/Moeez-Muslim/mailcow-drbd-failover/actions/workflows/failover.yml/badge.svg" alt="Failover tests"></a>
  <a href="https://github.com/Moeez-Muslim/mailcow-drbd-failover/releases"><img src="https://img.shields.io/github/v/release/Moeez-Muslim/mailcow-drbd-failover" alt="Latest release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/Moeez-Muslim/mailcow-drbd-failover" alt="License"></a>
</p>

**Automatic failover for [mailcow](https://mailcow.email).** When the mail server
dies, a second one takes over: same address, same data, every message that was
accepted. This takes about half a minute, and nobody has to get up for it.

![Recording of a failover. The active mail server is switched off, and for 30 seconds nothing can be sent. Then the other server is active and mail flows again. All 140 accepted messages are in the mailbox.](docs/images/demo.svg)

<p align="center"><sub>A real failover in the <a href="lab/README.md">lab</a>, shown three times as fast. You can repeat it with the same commands.</sub></p>

- **Nothing gets lost.** While both servers are up, a message is only confirmed when
  it is on the disks of both.
- **Never two active servers.** A small third machine has the deciding vote, so a
  broken cable cannot split the mail between the two.
- **mailcow stays as it is.** Its code is not modified, and its updates, scripts and
  documentation keep working.
- **One Ansible playbook** sets it all up. It refuses to use a disk if it finds
  anything on it.

## How it works

![Normally mail-a runs mailcow and DRBD copies every write to mail-b. When mail-a fails, mail-b runs mailcow with the same address and data.](docs/images/overview.svg)

[DRBD](https://linbit.com/drbd/) keeps the disks of both servers identical. A server
may only write while it sees at least one of the other two, and only a server that may
write gets mailcow and its address.
[drbd-reactor](https://github.com/LINBIT/drbd-reactor) starts mailcow there, and a
small service watches over it. [More about how it works](docs/how-it-works.md)

Most of the time goes into starting mailcow:

![DRBD needs 6 seconds to notice that the server is gone. The standby takes the disk and the address in 2 seconds and starts mailcow in 18. After another 4 seconds the first message gets through.](docs/images/timeline.svg)

## What a mail user notices

The [tests](tests/e2e/test_failover.py) send and read mail without a pause while
they break something. Then they compare what the server had accepted with what is
in the mailbox. **No accepted message was lost in any of them.**

![Bar chart of the seconds without sending. The numbers are in the table below.](docs/images/outages.svg)

If Docker or a container fails, the service first tries to repair it. Only when that
has not helped for two minutes does it move mail to the other server.

<details>
<summary>All numbers, also for reading</summary>

| What happens | No sending for | No reading for | Messages accepted | Lost |
| --- | --- | --- | --- | --- |
| Active server loses power | 27 s | 25 s | 137 | 0 |
| Active server loses its network | 28 s | 26 s | 109 | 0 |
| Active server is rebooted | 31 s | 29 s | 120 | 0 |
| Planned switchover | 30 s | 28 s | 101 | 0 |
| Both mail servers lose power | 32 s | 29 s | 192 | 0 |
| Our own service crashes | 30 s | 28 s | 108 | 0 |
| Postfix container disappears | 36 s | 1 s | 152 | 0 |
| Docker stops working on the active server | 145 s | 143 s | 85 | 0 |
| Standby crashes | 5 s | 0 s | 149 | 0 |
| Cluster address is removed | 1 s | 0 s | 96 | 0 |
| Disk of the active server fails | 2 s | 0 s | 96 | 0 |
| Tie-breaker is gone | 2 s | 0 s | 94 | 0 |

</details>

Measured with version 0.1.0 on three virtual machines on a laptop, with a single small
mailbox. The times differ by a few seconds from run to run. GitHub repeats all of this
[every week](https://github.com/Moeez-Muslim/mailcow-drbd-failover/actions/workflows/failover.yml).

## Try it on your computer

With [Lima](https://lima-vm.io) on macOS or Linux, this creates three virtual
machines and installs everything on them:

```sh
git clone https://github.com/Moeez-Muslim/mailcow-drbd-failover
cd mailcow-drbd-failover
lab/lab.sh up
ansible-playbook -i lab/hosts.yml site.yml
```

Then let somebody send and read mail all the time, and pull the plug:

```sh
lab/lab.sh mail                    # in one terminal
limactl stop --force mailcow-a     # in another one
```

[More about the lab](lab/README.md)

## Set it up on your servers

You need two servers for mail with an empty disk each, a very small third one, and a
free IP address in their network. Fill in a copy of `inventory/example` and run

```sh
ansible-playbook -i inventory/production site.yml
```

The [installation guide](docs/installation.md) has the details, and
[Migration](docs/migration.md) explains how to move an existing mailcow into the
cluster.

Afterwards, `mailcow-failover status` tells you whether a failover would work right
now, and `mailcow-failover check` tells your monitoring system:

```console
# mailcow-failover status
mail-a        active       UpToDate  mailcow healthy for 3 d
mail-b        standby      UpToDate  ready
mail-witness  tie-breaker  -         connected

address  192.0.2.10/24
quorum   yes

ok  mail is running and a failover would work
```

## What it does not do

- **It is no backup.** A deleted mailbox is deleted on both disks at once.
- **It is not without interruption.** Connections break, and new ones wait for
  about half a minute.
- **It does not work in most clouds.** The address moves by ARP and NDP, which
  needs your own hardware, a normal hypervisor or a rented rack.
- **It does not protect against losing a whole site.** Every write waits for the
  other server, so both have to be close to each other.
- **Only Ubuntu 24.04 is tested**, on amd64 and arm64.
- **It has not seen years of production yet.** It has been broken on purpose many times,
  but in a lab. Test it with your own setup before you rely on it.

## Other ways to do it

| Alternative | What to expect |
| --- | --- |
| **mailcow's [cold standby](https://docs.mailcow.email/backup_restore/b_n_r-coldstandby/)** | Copies everything to a second server on a schedule. Much simpler, and works over any distance. You switch over by hand and lose what has arrived since the last copy. |
| **High availability in the hypervisor** | Proxmox, VMware and others restart the whole virtual machine on another host. If you already have shared storage, this may be all you need. It does not notice when mailcow is broken inside a virtual machine that is running. |
| **Active on both servers** | Not possible with mailcow. Dovecot 2.4 [no longer has](https://doc.dovecot.org/main/installation/upgrade/2.3-to-2.4.html) the replicator this was built on. |

## Documentation

- [How it works](docs/how-it-works.md)
- [Installation](docs/installation.md)
- [Migration](docs/migration.md) from an existing mailcow
- [Operations](docs/operations.md): updates, backups, monitoring, replacing servers
- [Troubleshooting](docs/troubleshooting.md)
- [Design decisions](docs/design-decisions.md), and what went wrong before them
- [Contributing](CONTRIBUTING.md) and [security](SECURITY.md)

## License

[MIT](LICENSE). This is a community project and not affiliated with mailcow, LINBIT or
Docker.

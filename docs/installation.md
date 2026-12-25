# Installation

To try it first without any servers, see [the lab](../lab/README.md).

## What you need

**Two mail servers** with

- Ubuntu 24.04 on amd64 or arm64, freshly installed
- enough memory and CPU for mailcow, see
  [its requirements](https://docs.mailcow.email/getstarted/prerequisite-system/).
  Either server has to be able to carry the whole load.
- an empty disk or partition for the mail, the same size on both. LVM volumes
  work too and can be grown later.
- a network between them that is fast and private. Every write waits for the
  other server's disk, so they belong in the same building or city.

**One witness**, a very small virtual machine (1 CPU, 1 GB of memory) with
Ubuntu 24.04. It must not depend on either of the mail servers, so do not run it
as a guest on the same host. It stores nothing and can be further away. A
container is not enough, because DRBD is a kernel module.

**One extra IP address** in the network of the mail servers. It belongs to
whichever server is active, and it is the only address clients and other mail
servers ever see.

> [!IMPORTANT]
> The servers announce the address themselves (ARP and NDP). That works on your
> own hardware, on most hypervisors and in rented racks. Many clouds drop
> traffic for addresses that they did not assign to a server and need an API
> call to move one. This is not supported yet.

These ports have to be open between the servers:

| Port | From | To |
| --- | --- | --- |
| 7789/tcp | all three | all three |
| 22/tcp | both mail servers | both mail servers |

Your own computer needs `ansible-core` 2.16 or later and SSH access to all
three servers with a user that may use `sudo`.

## DNS

Point everything to the cluster address and nothing to the servers' own
addresses:

| Record | Value |
| --- | --- |
| `mail.example.org` A | the cluster address |
| `mail.example.org` AAAA | the second cluster address, only if you set `mailcow_vip6` |
| PTR of the cluster address | `mail.example.org` |
| `example.org` MX | `10 mail.example.org` |

mailcow sends from the cluster address too, so SPF and the reputation of the
address do not change in a failover.

## Install

```sh
git clone https://github.com/Moeez-Muslim/mailcow-drbd-failover
cd mailcow-drbd-failover
git checkout v0.1.0
cp -r inventory/example inventory/production
```

This is the latest [release](https://github.com/Moeez-Muslim/mailcow-drbd-failover/releases).
The `main` branch can contain changes that are not finished.

Fill in the addresses and disks in `inventory/production/hosts.yml` and the name
and cluster address in `inventory/production/group_vars/all.yml`. Git ignores
your copy. Then run:

```sh
ansible-playbook -i inventory/production site.yml
```

The playbook checks everything it can before it changes anything. It stops if it
finds anything on a disk, a port is taken, a server already has mailcow or another
machine uses the cluster address. It can be run again at any time, for example
after changing a setting or when a download has failed.

At the end it shows the state of the cluster:

```text
mail-a        active       UpToDate      mailcow healthy for 12 s
mail-b        standby      Inconsistent  12.4% in sync
mail-witness  tie-breaker  -             connected

address  192.0.2.10/24
quorum   yes

critical  the disk on mail-b is Inconsistent (12.4% in sync)
```

mailcow is ready to use now. The second disk is still being filled in the
background, and **failover is only possible once that is done**. Until then
`mailcow-failover status` reports the progress as a problem, because it is one.

Brand new or zeroed disks are identical already. For those, `drbd_initial_sync:
skip` saves the first copy.

## First steps

1. Open `https://mail.example.org/admin`, log in with mailcow's
   [default password](https://docs.mailcow.email/getstarted/install/) and change
   it.
2. Wait until `mailcow-failover status` says `ok  mail is running and a failover
   would work`.
3. **Test it before you rely on it.** Run `mailcow-failover switchover` on the
   active server. When that works, pull the plug on it.
4. Set up [monitoring and notifications](operations.md#monitoring). A standby
   that has been dead for months is no standby.
5. Set up [backups](operations.md#backups). Replication copies a deleted mailbox
   just as reliably as a new message.

## Settings

The most useful ones, for `group_vars/all.yml`:

| Setting | Default | Meaning |
| --- | --- | --- |
| `mailcow_conf` | `{}` | Any option from `mailcow.conf`, such as `SKIP_CLAMD: "y"` |
| `mailcow_vip6` | none | Second cluster address for IPv6. Both mail servers need IPv6 access to the internet then. Without it mailcow still works, but takes 15 to 20 seconds longer to start. |
| `failover_ping_address` | none | An address that always answers, such as the gateway. Set this if replication uses a network of its own, because DRBD does not notice when the other one fails. |
| `failover_after` | `120` | Seconds mailcow may be broken before it moves |
| `failover_notify_command` | none | Command to run when something happens, see [notifications](operations.md#notifications) |
| `drbd_initial_sync` | `full` | `skip` for disks that are known to be identical |
| `mailcow_filesystem` | `ext4` | or `xfs`. Only used when the disk is formatted for the first time. |
| `docker_daemon_extra` | `{}` | Merged into Docker's `daemon.json`, for mirrors or proxies |

The others are explained in the `defaults/main.yml` of each role.

Options that you change in `mailcow.conf` by hand stay as they are, except for
those listed in `mailcow_conf` and a few that the cluster depends on, such as
`SNAT_TO_SOURCE`.

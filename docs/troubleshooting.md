# Troubleshooting

## Where to look

```sh
mailcow-failover status                               # start here, on either mail server
journalctl -u mailcow-failover -u drbd-reactor        # what our service and drbd-reactor did
journalctl -k -g drbd                                 # what DRBD noticed
drbdadm status mailcow                                # DRBD's own view
```

On the active server, `docker compose ps` and `docker compose logs` in
`/opt/mailcow-dockerized` work as usual.

## The installation stops

**"DRBD 9 is not loaded"**, although it is installed: this is usually Secure
Boot. The kernel only loads modules signed with a key it knows, and DKMS signs
with a key of its own. Let the firmware know that key:

```sh
mokutil --import /var/lib/shim-signed/mok/MOK.der
```

It asks for a password that you make up. Reboot, choose *Enroll MOK* on the
console, enter the password, and run the playbook again.

**"Failed to update apt cache"**: a package source does not answer. Ansible does not
say which one, but `apt-get update` on that server does. LINBIT's packages come from
`ppa.launchpadcontent.net` and Docker's from `download.docker.com`. mailcow itself
needs `github.com`, `ghcr.io` and Docker Hub. A firewall has to let all of them
through.

**"already contains …"**: the disk in `drbd_disk` is not empty. The playbook
never overwrites anything. If it is the right disk and you do not need what is on
it, erase it with the command in the message. `wipefs --all` alone is not enough,
because it leaves most of an old filesystem's header in place. The message then
speaks of "data of an unknown kind".

**"already has mailcow"**: see [Migration](migration.md).

## No server is active

| What `status` says | Meaning |
| --- | --- |
| `quorum NO` | Fewer than two of the three machines see each other. Bring one back. If they are gone for good, see [When two of the three machines are gone](operations.md#when-two-of-the-three-machines-are-gone). |
| Both disks `Inconsistent` | The first copy never finished. Run the playbook again. |
| `mailcow was moved away and is still blocked from coming back` | Somebody used `drbd-reactorctl evict --keep-masked`. Allow this server again with `systemctl unmask --runtime drbd-services@mailcow.target`. |
| `mail-a has the disk, but mailcow is not running there` | If it stays like that for a minute, run `systemctl stop drbd-promote@mailcow` on that server. It lets go of the disk, and both servers try again. |
| `drbd-reactor is not running` | `systemctl start drbd-reactor` |

If none of this applies, mailcow does not start. `journalctl -u mailcow-failover`
says why. drbd-reactor tries again every 20 seconds, on both servers in turn.

## A server has rebooted by itself

It had to give up the disk and could not, because something kept it busy. See
[why](design-decisions.md#a-server-that-cannot-let-go-of-the-disk-reboots). What
it was is in the log of the previous boot:

```sh
journalctl --boot=-1 -u mailcow-failover -u drbd-promote@mailcow
```

## A server does not rejoin after a kernel update

```sh
uname -r
dkms status
modprobe drbd && cat /sys/module/drbd/version
```

If there is no module for this kernel, the headers were missing when it was
installed. Install `linux-headers-$(uname -r)`, run `dkms autoinstall` and then
`systemctl restart drbd@mailcow.target drbd-reactor`.

## "cannot reach … over SSH to check it"

Failover still works, but the standby's images are no longer kept up to date. Try
the connection by hand:

```sh
ssh -F none -i /etc/mailcow-failover/id_ed25519 \
    -o UserKnownHostsFile=/etc/mailcow-failover/known_hosts -o HostKeyAlias=peer \
    mailcow-failover@10.0.0.12 report
```

- *Permission denied*: `AllowUsers` or `AllowGroups` in the SSH server's
  configuration leaves out the user `mailcow-failover`.
- *Host key verification failed*: the other server was reinstalled. Run the
  playbook again.
- *Connection refused*: SSH listens on another port. Set `failover_ssh_port`.

## The address does not answer after a failover

The new server announces the address, so the switch and the router send traffic to
it. If they do not, something between them filters it:

- A cloud or hosting provider that only accepts addresses it assigned itself.
- IP filters in the hypervisor's firewall, for example in Proxmox.
- A router that ignores these announcements and keeps its old entry for minutes.

To see whether the server is reachable at all, look at `ip neigh` on another
machine in the same network. It should show the MAC address of the active server.

## Split brain

With three votes this cannot happen. It can if somebody switched off quorum while
the other server was still running. Then both run mailcow with the same address.
DRBD refuses to connect them (`StandAlone` in `drbdadm status mailcow`), because
each has mail the other one does not know.

Decide which side to keep. **What only the other one has will be thrown away**, so
copy it to a third place first. This lists the messages there since a certain time:

```sh
find /srv/mailcow/volumes/vmail-vol-1 -type f -newermt "2026-12-25 06:00"
```

On the server whose data you give up, stop mailcow and let DRBD overwrite the
disk:

```sh
systemctl stop drbd-reactor drbd-promote@mailcow
drbdadm disconnect mailcow
drbdadm connect --discard-my-data mailcow
```

On the one you keep, connect again:

```sh
drbdadm adjust mailcow
```

When `drbdadm status mailcow` shows both as `UpToDate`, let the first one take part
again. This also switches its quorum on:

```sh
drbdadm adjust mailcow
systemctl start drbd-reactor
```

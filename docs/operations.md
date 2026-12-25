# Operations

Everything here is done as root on one of the mail servers, unless it says
otherwise.

| Command | Purpose |
| --- | --- |
| `mailcow-failover status` | Show all servers and anything that needs attention |
| `mailcow-failover check` | The same in one line with an exit code, for monitoring |
| `mailcow-failover switchover` | Move mailcow to the other server |
| `mailcow-failover up` | Apply changes to `mailcow.conf`, instead of `docker compose up -d` |
| `mailcow-failover update` | Update mailcow and copy its new images to the standby |
| `mailcow-failover maintenance on` | Pause repairs and health-based failovers, `off` to resume |
| `mailcow-failover is-active` | Exit code 0 on the active server, for cron jobs |

mailcow's own directory, scripts and `docker compose` commands work as they
always do, on the active server. On the standby `/opt/mailcow-dockerized` leads
nowhere, because the disk is not mounted there.

## Updating mailcow

```sh
mailcow-failover update
```

This runs mailcow's `update.sh`, starts mailcow again and copies the new images
to the standby. Anything you add is passed on to `update.sh`, for example
`--force`. As with any mailcow server, mail is down for a minute or so while all
containers are replaced.

Without the last step, a failover right after an update would have to download
the images first. If you run `update.sh` yourself, follow it with
`mailcow-failover sync-images`. A timer does the same every 15 minutes.

## Updating Ubuntu

Do one server at a time, and look at `mailcow-failover status` before you go on
to the next one.

1. Update and reboot the standby. Wait for `ok`.
2. Run `mailcow-failover switchover` on the active server.
3. Update and reboot the server that is the standby now. Wait for `ok`.
4. Update and reboot the witness.

DRBD 9 is not part of Ubuntu's kernel. DKMS builds it whenever a new kernel is
installed. If that failed, `status` warns *before* the reboot:

```text
warning   mail-b: kernel 6.8.0-91-generic has no DRBD 9 module, this node will not rejoin after a reboot
```

`dkms status` and `/var/lib/dkms/drbd/` tell why. The witness is not checked for
this, so have a look there yourself.

If you let servers reboot automatically after updates, give each of them a
different time.

Updating Docker restarts all containers. Do it on the standby first, then switch
over.

## Updating this project

Read the [release notes](https://github.com/Moeez-Muslim/mailcow-drbd-failover/releases)
first. Then get the new version on your own computer and run the playbook again:

```sh
git fetch --tags
git checkout <version>
ansible-playbook -i inventory/production site.yml
```

Your inventory stays as it is, because Git ignores it. mailcow keeps running, and the
service that watches it continues as the new version.

## Maintenance mode

Use it when you stop containers on purpose:

```sh
mailcow-failover maintenance on "moving the database"
docker compose stop mysql-mailcow
…
mailcow-failover maintenance off
```

While it is on, nothing is repaired or moved because of bad health. If the whole
server fails, the other one still takes over. mailcow's own scripts are
recognised, so they do not need this.

## Changing settings

Change them in the inventory and run the playbook again. It applies them to
mailcow if needed, and clients have to wait while containers restart.

You can also edit `mailcow.conf` on the active server, as on any mailcow server.
Then run `mailcow-failover up`. It does what `docker compose up -d` does, but the
monitoring knows about it and does not get in the way.

Some settings touch Docker's own configuration or the network between the
containers: `mailcow_vip6`, `docker_daemon_extra` and `ENABLE_IPV6`. In the lab, mail
was down for 20 to 80 seconds then.

## Backups

Replication protects against broken servers. It does not protect against a
deleted mailbox, a bad update or an attacker, all of which reach the second disk
in the same millisecond. You still need backups, and they must not be on the
replicated disk.

mailcow's script works as usual. Put the same line in `/etc/cron.d/mailcow-backup`
on both servers, and only the active one will run it:

```text
0 3 * * * root mailcow-failover is-active && MAILCOW_BACKUP_LOCATION=/mnt/backup /opt/mailcow-dockerized/helper-scripts/backup_and_restore.sh backup all --delete-days 7
```

## Notifications

`failover_notify_command` is run through the shell on every event. It gets:

| Variable | Content |
| --- | --- |
| `FAILOVER_EVENT` | `active`, `degraded`, `recovered` or `failover` |
| `FAILOVER_NODE` | Name of the server that reports it |
| `FAILOVER_MESSAGE` | One sentence about what happened |

`active` means that mailcow has come up on this server, `degraded` that it has a
problem, and `failover` that it is being moved because the problem would not go
away.

```yaml
failover_notify_command: >-
  curl --silent --max-time 20 --data "$FAILOVER_MESSAGE" https://ntfy.example.org/mail
```

Do not send these messages through the mail server they are about.

## Monitoring

Notifications tell you what a running server has noticed. They cannot tell you
that a server is gone. For that, run this on **both** mail servers from your
monitoring system:

```console
# mailcow-failover check
CRITICAL - mail-b is not connected, there is no second copy of new mail
```

The exit code is 0 for OK, 1 for a warning, 2 for critical and 3 if the check
itself failed. Nagios, Icinga and Checkmk understand that. For other systems there is
`mailcow-failover status --json` with all the details.

Both servers give the same answer as long as they can reach each other. Ask both
anyway, because a dead server cannot answer.

It reports what would make the *next* failover go wrong: a standby that is not
connected or not in sync, a witness that one of them cannot reach, a Docker that is
not running, images that are not there yet, a program that has taken one of
mailcow's ports, a volume that is not on the replicated disk, or a kernel without
DRBD 9.

## Replacing a server

1. Install Ubuntu on the new one. Give it the host name and addresses of the old
   one, and an empty disk that is at least as large.
2. If its disk has another name, change `drbd_disk` in the inventory.
3. Run the playbook again.

mailcow keeps running in the meantime. The new server copies the whole disk and
becomes the standby. The witness is replaced in the same way.

## Replacing a disk

When a disk fails, DRBD stops using it and the server carries on with the disk of
the other one, over the network. Mail is not interrupted, but there is only one
copy left.

1. If it is the active server that lost its disk, run `mailcow-failover
   switchover`.
2. Put in the new disk. It has to be at least as large. Change `drbd_disk` in the
   inventory if its name is different.
3. Run the playbook again. If the disk has been used before, it stops and tells you
   how to erase it.

DRBD fills the new disk with 100 MB/s, so 1 TB takes about three hours. If your
network and disks can do more, set this in the inventory:

```yaml
drbd_disk_options: {c-max-rate: 500M}
```

## Growing the disk

Make the disks of both servers larger first. With LVM volumes this works while mail
is running. If a virtual machine has to be off for it, do the standby first, wait
for `ok`, run `mailcow-failover switchover` and then do the other one.

Then on the active server:

```sh
drbdadm resize mailcow
resize2fs /dev/drbd1000      # xfs_growfs /srv/mailcow for XFS
```

## When two of the three machines are gone

One machine alone has no majority, so it will not run mailcow. It cannot know
whether the others are really dead. You can.

> [!CAUTION]
> Only do this if you are sure that the other mail server is **off and stays off**.
> If it is still running somewhere, both will accept mail, and one side's mail
> will be lost when you put them back together.

On the surviving mail server:

```sh
drbdsetup resource-options mailcow --quorum=off
```

drbd-reactor notices and starts mailcow right away. Then replace the other
machines as described above. The playbook also switches quorum on again, and until
then `mailcow-failover status` reminds you that it is off.

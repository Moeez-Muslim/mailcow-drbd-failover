# How it works

## Who does what

| Part | Job |
| --- | --- |
| DRBD 9 | Writes every block to both disks before it confirms the write, as long as both servers are up. Lets a server write only while it sees at least one of the other two. |
| drbd-reactor | Runs on both mail servers. When no server is active, it makes its own one active, mounts the disk and starts one systemd service. |
| `mailcow-failover.service` | That service. It takes the cluster address, starts mailcow, watches it, and stops it again before the disk goes away. |
| Witness | Runs DRBD without a disk. It holds no mail and is only there to be the third vote. |

There is no other cluster software. DRBD already knows which servers are alive
and which copy of the data is current, so nothing else gets to have an opinion
about that.

Any one of the three can fail. Without the witness nothing changes at first.
Without the standby mail goes on too, but there is only one copy of what is new.
DRBD remembers which blocks have changed and copies them when the standby is back.

## What is on the replicated disk

```text
/srv/mailcow
├── mailcow-dockerized/     mailcow's directory with mailcow.conf, certificates and your changes
├── volumes/                one directory per Docker volume: mail, indexes, database, queue, keys
└── .mailcow-failover/      when the last failovers happened
```

`/opt/mailcow-dockerized` is a link into it, so mailcow's documentation and
scripts work as they are.

Because all of this is on one disk, all of it always comes from the same moment.
There is no way for the database to be newer than the mail, or for a message to
be in the queue and not in the log. What the standby finds when it takes over is
what a single server finds after a power cut, and MariaDB, Postfix and Dovecot are
built to recover from that without losing anything.

> [!NOTE]
> Redis is different. In mailcow it writes to disk only every few minutes, and on
> a quiet server only once an hour. After a crash the newest part of what it holds
> is gone: log lines and statistics in mailcow's interface, what the spam filter
> has just learned, and a DKIM key if it was created right before. After a planned
> switchover nothing is missing.

The volumes are ordinary Docker volumes that point to a directory on the disk.
The service creates them before Docker Compose sees them, with the labels
Compose would set. No mailcow file has to be changed for this, and a volume that
a mailcow update adds is replicated from its first start.

Container images are not on the replicated disk. The active server copies them
to the standby over SSH, so a failover never waits for a download. Images are
compared by content and not by name, because some of mailcow's tags move. An
older MariaDB on the standby could not open the files of a newer one.

## What happens in a failover

1. The active server dies. DRBD on the other two notices when it no longer
   answers, which takes up to 6 seconds.
2. The standby and the witness are two of three, so they may go on. drbd-reactor
   on the standby makes its disk writable and mounts it.
3. The service takes the cluster address and announces it to the network.
4. mailcow starts. Until logins work, requests for new connections are dropped
   instead of refused or answered with an error. Mail clients and other mail
   servers repeat them by themselves, so most users only see a delay.
5. Messages that were accepted but not delivered yet are in Postfix's queue on the
   replicated disk. They are delivered now. One that was just being delivered can
   arrive twice.
6. When the dead server comes back, it removes the containers it still has, copies
   the blocks that changed in the meantime and becomes the standby.

This is one power cut in the lab, seen by somebody who sends mail all the time:

![DRBD needs 6 seconds to notice that the server is gone. The standby takes the disk and the address in 2 seconds and starts mailcow in 18. After another 4 seconds the first message gets through.](images/timeline.svg)

The first few messages can take several seconds to be accepted, because the spam
filter needs many DNS lookups and the DNS cache starts out empty.

mailcow does not move back by itself. Both servers are equal, and every move
interrupts mail.

A planned switchover goes the same way. It starts with a clean stop, and only if
the other server is fit to take over.

## Why both servers can never write at once

Two servers that both accept mail for the same mailbox is the one failure that
cannot be repaired without losing something. It happens when they lose sight of
each other and each believes the other one is dead.

With three votes this cannot happen. A server that sees neither of the others
loses quorum, and from that moment on every write to the replicated disk fails.
It does not have to notice anything or decide anything for that. Postfix cannot
store a message without writing it, so it cannot confirm one that the other side
will never see. The sender keeps the message and delivers it to the new active
server.

The cut-off server then stops mailcow and gives up the address. If it cannot
release the disk, it reboots.

## Health checks

DRBD only knows about servers and disks. The service checks mailcow itself:

| What | How often |
| --- | --- |
| Are the containers mail depends on running, and not reported as unhealthy? | every 10 seconds |
| Do Postfix, Dovecot and rspamd answer? | every minute |
| Can the login backend reach MySQL and Redis? | every minute |
| Can the replicated disk be written to? | every minute |
| Does `failover_ping_address` answer, if one is set? | every minute |
| Is the cluster address still there? | every 2 seconds |

If something is wrong it does the least disruptive thing first. For 30 seconds it
leaves the problem to Docker and to mailcow's own watchdog. Then it runs
`docker compose up`, which brings back anything that is missing. After 2 minutes
it moves mailcow to the other server, provided that one is fit to take over.

If both servers have had such problems, it stays where it is after two moves within
an hour. Moving mail back and forth would only add downtime.

While one of mailcow's own scripts is running (`update.sh`,
`backup_and_restore.sh`, `create_cold_standby.sh`) or maintenance mode is on,
health problems are ignored. The failure of a whole server is not.

## The connection between the two mail servers

Each server can ask the other four things over SSH: how it is doing, which images
it has, to load new images and to delete old ones. The key is only good for these
four commands. The user it belongs to has no password, and `sudo` allows it
nothing else.

This connection is a convenience. Failover works without it, because everything
that matters for that goes through DRBD.

DRBD authenticates its connections with a shared secret but does not encrypt
them. Replication needs a private network or a VPN between the servers.

# Design decisions

Why things are the way they are. Several of these were different at first, and
changed because a test in the lab broke them.

## DRBD decides, and nothing else does

The usual recipe for a pair of servers is keepalived for the address and scripts
that promote DRBD when the address moves. That makes two systems with two
opinions about who is alive. When the network between the servers fails,
keepalived gives both of them the address, and the scripts then have to keep
both from going active.

Here the question is only asked once. DRBD needs a majority of three votes to
allow writing, and everything else follows from that: whoever can write mounts
the disk, and whoever has the disk takes the address.

## drbd-reactor instead of Pacemaker

Pacemaker can do all of this and much more. It brings its own membership layer
next to DRBD's, and it needs a way to power off a server from outside (STONITH)
to be safe. Many small setups do not have one, and then switch the safety off.

drbd-reactor is a small daemon that reacts to DRBD's own quorum. A server that
loses quorum cannot write any more, which is what powering it off is meant to
achieve.

The price is that a server which has only half died is judged by DRBD alone. That
is why mailcow's health is checked separately.

## Everything is on the replicated disk

It would be enough to replicate the mail and use other means for the rest: a
Galera cluster for MariaDB, replication for Redis, a copy job for the
configuration. Each of them has its own failure modes, and after a failover they
would not agree with each other.

One disk for everything has one failure mode, and it is the best understood one:
a power cut.

mailcow's own hook for replicating mail between two servers uses Dovecot's
replicator, which Dovecot 2.4 no longer has.

## Volumes are prepared in advance, not written into Compose files

The obvious way to move Docker volumes to another disk is an override file with a
`driver_opts` section for each. When a mailcow update adds a volume, it is
missing there, and nobody notices until a failover loses it.

So the service asks Compose for the list of volumes before every start and
creates those that do not exist yet. If one ends up on the local disk anyway,
`mailcow-failover check` reports it.

## A new network needs a full stop

When IPv6 is switched on or off, Docker Compose replaces the network between the
containers while they are running. It connects them again, but without their fixed
addresses. The DNS server has one of these, so afterwards no container found any
other, and no repair helped.

The service now compares the network with the one Compose wants. If they differ, it
stops mailcow completely before it starts it again.

## One service for the address and the containers

At first these were two systemd services, one after the other. When both failed at
the same time, systemd did not wait for the containers of the second to stop
before it unmounted the disk under them. The disk was busy, DRBD could not let go
of it, and the server rebooted.

systemd orders the start and stop of services, but not the cleanup after a
failure. With only one service there is nothing to order.

## Only drbd-reactor starts mailcow

For a switchover, `drbd-reactorctl evict` blocks mailcow on the active server until
the other one has taken over. If that does not happen within a minute, it starts
mailcow on the old server again, all by itself. In a test where neither server could
start mailcow, this went wrong: drbd-reactor did not know about that start, so
nobody cleaned up after it. The old server kept the disk without running anything,
the other one could not have it, and it would have stayed like that forever.

Now `evict` only blocks and unblocks. Every start is left to drbd-reactor, which
lets go of the disk after a failure and tries again, on both servers in turn. When
the cause is gone, mail comes back without any help.

## A server that cannot let go of the disk reboots

If something keeps the disk busy when a server has to give it up, there are two
options: stay half active, or reboot. A reboot is the only one with a known
result. The other server is waiting, so it costs nothing.

It is the last resort, though. Before that, the service stops mailcow, then
removes the containers by force, then kills them without Docker's help, and
finally ends any other program that uses the disk. A forgotten shell in mailcow's
directory is enough to keep it busy. A planned switchover refuses to start in that
case and names the program.

## Clients wait, they do not get errors

Dovecot answers a few seconds before it can check a password. Mail clients that
came back in those seconds were told that the login had failed. Many react by
asking the user for a new password, and Dovecot then slows down every login from
the same address.

Now the server drops requests for new connections until a login would work. A
client's system repeats such a request by itself after 1, 2 and 4 seconds, so all
the user sees is a delay. The firewall rule expires after 60 seconds, so no
mistake in our code can keep the ports closed.

The same happens the other way round when a server stops. nginx and PHP, which
check the passwords, are gone before Dovecot is.

## Dead locks are removed

This one only shows up when a server fails while mail is being delivered. Dovecot
locks a mailbox with a file that names the process and the host. After a power
cut, the lock is still there. On a single server Dovecot sees that the process is
gone and carries on. After a failover the host is a container that no longer
exists, so it waited two minutes, and until then the mailbox did not open.

The service deletes locks that are older than its own start. Nothing on this
server can hold them, and the other server cannot write to the disk.

## The queue is flushed whenever mailcow comes back

Postfix confirms a message once it is safely in its queue, and delivers it a moment
later. If the server fails in between, the other one finds the message in the
queue and has to deliver it.

It did, but often only minutes later. mailcow runs a second queue manager for its
watchdog, on the same queue. When both start and find messages there, they get in
each other's way, and put some of them back with a time stamp in the future. In 12
out of 12 restarts with waiting messages, some were left behind like that. One
`postqueue -f` after the start delivers them right away.

The same happens when only Postfix starts again, for example after a repair. That was
missed at first. The failure tests rarely had a message in the queue at the right
moment, and one run in many was too slow. Now the test makes sure that there is one.

## Containers without data are stopped quickly

Some of mailcow's containers ignore the request to stop, and Docker kills them
after 10 to 30 seconds. They have nothing to save, so they get 3 seconds here.
MariaDB, Redis, Postfix, Dovecot and rspamd get all the time mailcow allows.

Together with a quicker first health check for Unbound this cut a planned
switchover from 56 to 28 seconds.

## No automatic return

When the failed server is back, mail stays where it is. The servers are equal, so
moving back has no benefit and costs another interruption. It would also be the
first step of an endless loop if the server has a fault that comes and goes.

## Health problems move mail only as a last resort

Restarting a container takes seconds, a failover takes half a minute. So the
service first waits, then repairs, and only then moves. Beforehand it asks the other
server whether it is fit. If both have had such problems within the last hour, mail
moves no more than twice. Without that limit, a full disk or a broken update would
send it back and forth forever.

## An `ok` has to be true

A false alarm is annoying. A false `ok` is worse, because nobody looks any further, and
the truth only comes out when the first server is dead. In the lab, all of these once
got an `ok`:

- Somebody installs `mailutils` on the standby. That brings Postfix along, which takes
  port 25, and mailcow cannot start there.
- A firewall separates the standby from the witness, but not from the active server.
  When that one fails, the standby is alone and has no majority.
- The installation was interrupted at the wrong moment, and drbd-reactor on the second
  server had never read its configuration.

No server can see all of this by itself. So each of them reports what it needs, what
it has and whom it can reach, and `check` compares the two reports. The answer is the
same on both.

There are certainly cases it does not know yet, and it does not replace ordinary
monitoring. It will not notice that the system disk of the standby is full, for
example. The only complete test is a switchover, and updating Ubuntu is a good
occasion for one.

## A Python tool without dependencies

The logic on the servers is one file that only needs what Ubuntu brings along. It
has unit tests, it can be read from top to bottom, and there is nothing to
install or update on a machine that has to work when everything else does not.

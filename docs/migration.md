# Migration

How to move an existing mailcow into the cluster. Mail, accounts, passwords, DKIM
keys and settings all come along. Most of the copying is done while the old server
is running. Mail is only down in steps 3 and 4, which took 83 seconds in the lab
with one small mailbox.

You need the old server and three new machines. When everything works, the old
server can take the place of one of them, see
[Replacing a server](operations.md#replacing-a-server).

## 1. Prepare

- Update mailcow on the old server, so that both sides run the same version.
- Set up the cluster as described in [Installation](installation.md), with the
  same `mailcow_hostname`. It gets an empty mailcow, which is fine.
- If the address changes, lower the TTL of your DNS records to a few minutes.
- Allow root on the active cluster server to log in to the old server over SSH.

## 2. Copy while the old server is running

On the active cluster server, as root, stop the empty mailcow:

```sh
mailcow-failover maintenance on "migration"
cd /opt/mailcow-dockerized && docker compose down
```

Then copy the old server's data over it:

```sh
old=root@192.0.2.5

copy() {
  rsync -aHAX --numeric-ids --delete "$old:/opt/mailcow-dockerized/" /srv/mailcow/mailcow-dockerized/
  for volume in /srv/mailcow/volumes/*/; do
    rsync -aHAX --numeric-ids --delete \
      "$old:/var/lib/docker/volumes/mailcowdockerized_$(basename "$volume")/_data/" "$volume"
  done
}

copy
```

This may take hours for a big server, and nobody notices.

## 3. Copy what has changed since

From here on mail is down. On the old server:

```sh
cd /opt/mailcow-dockerized && docker compose down
```

On the cluster server, in the same shell as before:

```sh
copy
```

> [!WARNING]
> Do not skip the second copy. A database that is copied while it is running
> cannot be used.

## 4. Start

The copied `mailcow.conf` has the old server's settings. Run the playbook again
to put the cluster's settings back:

```sh
ansible-playbook -i inventory/production site.yml
```

Then on the cluster server:

```sh
mailcow-failover up
mailcow-failover maintenance off
mailcow-failover check
```

The playbook has usually started mailcow already. Then `up` changes nothing.

Log in, send a message and look into a few mailboxes.

If the old server had a `docker-compose.override.yml`, it is now used in the
cluster too. Add the `unbound-mailcow` section from
[ours](../roles/mailcow/files/docker-compose.override.yml) to it, which saves up
to half a minute in every failover.

## 5. Switch over

Either point DNS to the cluster address, or let the cluster take over the
address of the old server. Then DNS and the reputation of the address stay as they
are: remove it from the old server, set it as `mailcow_vip` and run the playbook
once more.

Leave the old server switched off but intact for a while. Until new mail has
arrived in the cluster, starting it again is all it takes to go back.

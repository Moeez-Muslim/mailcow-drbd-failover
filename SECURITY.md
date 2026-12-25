# Security

Please report security problems privately with GitHub's
[report form](https://github.com/Moeez-Muslim/mailcow-drbd-failover/security/advisories/new),
not in a public issue.

Only the latest version gets fixes. Problems in mailcow, DRBD or drbd-reactor
themselves belong to those projects.

## What to know when you run this

- Replication is authenticated but **not encrypted**. Use a private network or a
  VPN between the servers.
- The two mail servers trust each other. Each can load container images on the
  other one, which amounts to root access there. The SSH key for it is only
  readable by root and can do
  [four things](docs/how-it-works.md#the-connection-between-the-two-mail-servers).
- The witness holds no mail and has no access to the mail servers. It does know
  the replication secret.

# mailcow-drbd-failover

Automatic failover for [mailcow](https://github.com/mailcow/mailcow-dockerized),
built on DRBD 9 and drbd-reactor and deployed with Ansible.

Two mail servers hold identical copies of all mail data. One runs mailcow, the
other stands by. If the active server dies, the standby takes over the data, the
IP address and the mail stack on its own. A small third machine acts as
tie-breaker, so a network fault can never leave both servers active.

**Status:** under construction. Nothing here is ready for use yet.

This is a community project. It is not affiliated with or supported by the
mailcow project.

## License

[MIT](LICENSE)

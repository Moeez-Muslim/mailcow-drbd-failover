# Contributing

Bug reports and pull requests are welcome. Please open an issue before you start
on something big.

## Reporting a problem

Tell us what you expected and what happened, and add from **both** mail servers

- the output of `mailcow-failover status --json`
- the log of the time it happened:
  `journalctl -u mailcow-failover -u drbd-reactor --since "10 minutes ago"`

Look through them first and replace addresses and names that you do not want to
publish. Report security problems [privately](SECURITY.md).

## Working on it

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
```

GitHub runs these for every pull request:

```sh
yamllint --strict .
ansible-lint --offline
ansible-playbook --syntax-check -i inventory/example site.yml
ruff check . && ruff format --check .
mypy roles/failover/files/mailcow_failover.py
shellcheck lab/lab.sh && shfmt -d -i 2 -ci lab/lab.sh
pytest
```

They cannot tell whether a failover works. For changes to the roles or the tool,
also run the tests that break [the lab](lab/README.md) on purpose, at least the
ones that fit your change. GitHub repeats all of them once a week.

## Some principles

- **DRBD decides who is active.** Nothing else may.
- **No accepted message may get lost.** When in doubt, stop mail.
- **`check` never says `ok` if a failover would fail.** If you find such a case,
  please report it, even if you do not know how to fix it.
- **The tool on the servers has no dependencies**, only Python from Ubuntu.
- **mailcow's own files stay as they are**, so its updates and documentation
  keep working.

[Design decisions](docs/design-decisions.md) has the reasons.

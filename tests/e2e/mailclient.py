#!/usr/bin/env python3
"""A mail user who never stops sending, and who counts afterwards.

Runs on a machine outside the pair. It submits numbered messages through the
cluster address, without pause and over a new connection each time, and logs in
over IMAP alongside. When its input is closed it stops, waits for the queue to
be delivered and compares: every message that was answered with "250" has to be
in the mailbox. The result is one JSON object on standard output.

With --watch it is made for people: it shows every second what gets through, and
Ctrl-C stops it.

Only needs the Python standard library.
"""

import argparse
import collections
import contextlib
import imaplib
import itertools
import json
import re
import smtplib
import ssl
import sys
import threading
import time
import uuid

# The test server has a self-signed certificate.
TLS = ssl.create_default_context()
TLS.check_hostname = False
TLS.verify_mode = ssl.CERT_NONE


class StepError(Exception):
    """Something failed, with the step it failed in."""


@contextlib.contextmanager
def step(name):
    try:
        yield
    except (OSError, smtplib.SMTPException, imaplib.IMAP4.error) as problem:
        raise StepError(f"{name}: {type(problem).__name__}: {problem}") from None


class Worker(threading.Thread):
    """Repeats one action and remembers when it worked and when it did not.

    The action says itself when it had worked. It still has to end the connection,
    and that can hang for many seconds when the server has just died.
    """

    def __init__(self, action, stop, interval, delay=0.0):
        super().__init__(daemon=True)
        self.action = action
        self.stop = stop
        self.interval = interval
        self.delay = delay
        self.attempts = []

    def run(self):
        self.stop.wait(self.delay)
        while not self.stop.is_set():
            try:
                value, moment = self.action()
                error = None
            except StepError as problem:
                value, moment, error = None, time.monotonic(), str(problem)
            self.attempts.append({"moment": moment, "value": value, "error": error})
            self.stop.wait(self.interval)


def send_one(options, run):
    number = f"{run}.{uuid.uuid4().hex[:12]}"
    text = (
        f"From: <{options.user}>\r\nTo: <{options.user}>\r\n"
        f"Message-ID: <{number}@e2e.invalid>\r\nSubject: {number}\r\n\r\n"
        "Still there after the failover?\r\n"
    )
    with step("connect"):
        client = smtplib.SMTP_SSL(options.host, 465, timeout=options.timeout, context=TLS)
    client.sock.settimeout(options.patience)
    try:
        with step("login"):
            client.login(options.user, options.password)
        with step("send"):
            client.sendmail(options.user, [options.user], text)
        accepted = time.monotonic()
    finally:
        # What happens to the goodbye does not change what was accepted.
        with contextlib.suppress(OSError, smtplib.SMTPException):
            client.quit()
    return number, accepted


@contextlib.contextmanager
def mailbox(options):
    with step("connect"):
        client = imaplib.IMAP4_SSL(options.host, 993, ssl_context=TLS, timeout=options.timeout)
    client.sock.settimeout(options.patience)
    try:
        with step("login"):
            client.login(options.user, options.password)
        with step("open inbox"):
            client.select("INBOX", readonly=True)
        yield client
    finally:
        with contextlib.suppress(OSError, imaplib.IMAP4.error):
            client.logout()


def log_in(options):
    with mailbox(options):
        return "ok", time.monotonic()


def delivered(options, run):
    """Numbers of this run's messages in the mailbox, one entry per copy."""
    with mailbox(options) as client, step("search"):
        found = client.search(None, "SUBJECT", run)[1][0].split()
        if not found:
            return []
        parts = client.fetch(b",".join(found).decode(), "(BODY.PEEK[HEADER.FIELDS (SUBJECT)])")[1]
    text = b"".join(part[1] for part in parts if isinstance(part, tuple)).decode()
    return re.findall(rf"^Subject: ({re.escape(run)}\.\w+)", text, re.MULTILINE)


def successes(workers):
    """When something worked, whichever connection it was."""
    return sorted(
        attempt["moment"]
        for worker in workers
        for attempt in list(worker.attempts)
        if attempt["error"] is None
    )


def outage(workers, begun, stopped):
    """Longest time without a success."""
    moments = [begun, *(moment for moment in successes(workers) if moment < stopped), stopped]
    return max(after - before for before, after in itertools.pairwise(moments))


def errors(workers):
    return collections.Counter(
        attempt["error"] for worker in workers for attempt in worker.attempts if attempt["error"]
    )


def watch(smtp, imap, begun):
    """Show every second what gets through, until somebody presses Ctrl-C."""

    def state(workers):
        silence = time.monotonic() - max(successes(workers), default=begun)
        return "ok" if silence < 2 else f"nothing for {silence:.0f} s"

    with contextlib.suppress(KeyboardInterrupt):
        while True:
            time.sleep(1)
            print(
                f"{time.strftime('%H:%M:%S')}  {len(successes(smtp)):4} messages accepted"
                f"   sending: {state(smtp):18} reading: {state(imap)}",
                flush=True,
            )
    print("\nwaiting for the last deliveries")


def in_words(result):
    if result["lost"]:
        fate = f"{len(result['lost'])} of them are LOST"
    else:
        fate = "all of them are in the mailbox"
    return (
        f"{result['accepted']} messages accepted, {fate}\n"
        f"longest interruption: {result['smtp_outage']:.0f} s for sending, "
        f"{result['imap_outage']:.0f} s for reading"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", required=True)
    parser.add_argument("--user", required=True)
    parser.add_argument("--password", required=True)
    parser.add_argument("--timeout", type=float, default=3, help="for a connection")
    parser.add_argument("--patience", type=float, default=15, help="for an answer")
    parser.add_argument("--drain", type=float, default=120, help="wait this long for deliveries")
    parser.add_argument("--watch", action="store_true", help="show what happens until Ctrl-C")
    options = parser.parse_args()

    run = uuid.uuid4().hex[:10]
    stop = threading.Event()
    # Several connections, slightly apart, so that one that hangs until its
    # timeout does not hide when the server came back.
    smtp = [Worker(lambda: send_one(options, run), stop, 0.4, delay=n / 5) for n in range(4)]
    imap = [Worker(lambda: log_in(options), stop, 0.4, delay=n / 5) for n in range(4)]
    begun = time.monotonic()
    for worker in smtp + imap:
        worker.start()
    if options.watch:
        watch(smtp, imap, begun)
    else:
        sys.stdin.read()

    # Go on until both have worked once more, so that every outage has an end.
    asked = time.monotonic()
    recovered = False
    while not recovered and time.monotonic() < asked + 2 * options.patience:
        time.sleep(0.1)
        recovered = all(max(successes(workers), default=0) > asked for workers in (smtp, imap))
    stopped = time.monotonic()
    stop.set()
    for worker in smtp + imap:
        worker.join(timeout=2 * options.patience)

    accepted = {
        attempt["value"] for worker in smtp for attempt in worker.attempts if attempt["value"]
    }
    copies, drain_errors = [], collections.Counter()
    while time.monotonic() < stopped + options.drain:
        try:
            copies = delivered(options, run)
        except StepError as problem:
            drain_errors[str(problem)] += 1
        if accepted <= set(copies):
            break
        time.sleep(1)

    result = {
        "accepted": len(accepted),
        "lost": sorted(accepted - set(copies)),
        "duplicates": len(copies) - len(set(copies)),
        # Delivered although the client never got to see the "250".
        "unconfirmed": len(set(copies) - accepted),
        "recovered": recovered,
        "smtp_outage": outage(smtp, begun, stopped),
        "imap_outage": outage(imap, begun, stopped),
        "smtp_errors": errors(smtp),
        "imap_errors": errors(imap),
        "drain_errors": drain_errors,
        "drain_seconds": time.monotonic() - stopped,
    }
    print(in_words(result) if options.watch else json.dumps(result))


if __name__ == "__main__":
    main()

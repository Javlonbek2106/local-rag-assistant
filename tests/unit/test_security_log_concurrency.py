"""M4.5.1.4: several processes write one security log (the web server, the worker and a command line do), also while it
rotates: no record is lost and no write fails. Measured before the fix with 6 processes and a tiny limit: 12 to 15 % of
the records were gone, most of them without any write reporting a failure."""

import json
import multiprocessing
import os
import time

import pytest

from rag import config
from rag.auth import events, secretfiles

PROCESSES, EACH, LIMIT = 5, 120, 3000


def write_many(directory, number, limit, queue):
    config.SECURITY_LOG_MAX_BYTES, config.SECURITY_LOG_BACKUPS = limit, 100_000  # nothing is deleted on purpose
    log = events.SecurityLog(directory)
    failures = sum(
        not log.emit("pairing_requested", "ok", event_ref=f"00000000-0000-0000-0000-{number:06d}{i:06d}")
        for i in range(EACH)
    )
    queue.put(failures)


def refs(directory):
    found = []
    for path in directory.iterdir():
        if path.name.startswith(events.FILE_NAME):
            found += [json.loads(line)["event_ref"] for line in path.read_text(encoding="utf-8").splitlines()]
    return found


def test_processes_that_write_and_rotate_at_the_same_time_lose_nothing(tmp_path):
    directory = tmp_path / "security"
    secretfiles.ensure_private_dir(directory)
    context = multiprocessing.get_context("spawn")
    queue = context.Queue()
    jobs = [context.Process(target=write_many, args=(directory, n, LIMIT, queue)) for n in range(PROCESSES)]
    for job in jobs:
        job.start()
    failures = sum(queue.get(timeout=300) for _ in jobs)
    for job in jobs:
        job.join(60)
    found = refs(directory)
    assert failures == 0
    assert len(found) == len(set(found)) == PROCESSES * EACH
    assert len([p for p in directory.iterdir() if p.name.startswith(events.FILE_NAME)]) > 3  # it did rotate


def test_the_lock_file_is_private_like_the_log(tmp_path):
    directory = tmp_path / "security"
    secretfiles.ensure_private_dir(directory)
    assert events.SecurityLog(directory).emit("pairing_requested", "ok")
    secretfiles.verify_private(directory / events.LOCK_NAME)


def test_a_writer_that_cannot_get_the_lock_in_time_fails_cleanly_and_the_log_is_unhealthy(tmp_path, monkeypatch):
    directory = tmp_path / "security"
    secretfiles.ensure_private_dir(directory)
    log = events.SecurityLog(directory)
    monkeypatch.setattr(events, "LOCK_WAIT_S", 0.3)
    with events._file_lock(directory):  # another process holds it (here: this one, through another handle)
        started = time.monotonic()
        assert log.emit("pairing_requested", "ok") is False and log.healthy is False
        assert time.monotonic() - started < 5
    assert log.emit("pairing_requested", "ok") is True and log.healthy is True  # and it recovers
    assert len(refs(directory)) == 1


def test_a_log_whose_file_cannot_be_appended_to_fails_cleanly_and_recovers(tmp_path):
    directory = tmp_path / "security"
    secretfiles.ensure_private_dir(directory)
    log = events.SecurityLog(directory)
    assert log.emit("pairing_requested", "ok")
    path = directory / events.FILE_NAME
    os.chmod(path, 0o444)  # read-only (on Windows: the read-only attribute)
    try:
        if os.access(path, os.W_OK):
            pytest.skip("this account can write to a read-only file")
        assert log.emit("pairing_requested", "ok") is False and log.healthy is False
    finally:
        os.chmod(path, 0o600)
    assert log.emit("pairing_requested", "ok") is True and log.healthy is True

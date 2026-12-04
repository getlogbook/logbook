import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

import logbook


class MyObject:
    def __init__(self, logger_func):
        self._logger_func = logger_func

    def __str__(self):
        self._logger_func("this debug message produced in __str__")
        return "<complex object>"


class FakeLock:
    def __init__(self):
        self._acquired = False
        self._deadlock_occurred = False

    def acquire(self):
        if self._acquired:
            self._deadlock_occurred = True
        self._acquired = True

    def release(self):
        self._acquired = False


def test_deadlock_in_emit():
    logbook_logger = logbook.Logger("logbook")
    obj = MyObject(logbook_logger.info)
    stream_handler = logbook.StreamHandler(stream=sys.stderr, level=logbook.DEBUG)
    stream_handler.lock = FakeLock()
    with stream_handler.applicationbound():
        logbook_logger.info("format this: {}", obj)
    assert not stream_handler.lock._deadlock_occurred


def test_record_logged_during_emit_is_emitted_afterwards():
    library_logger = logbook.Logger("library")

    class LibraryHandler(logbook.TestHandler):
        def emit(self, record):
            try:
                raise ValueError(record.message)
            except ValueError:
                library_logger.exception("failed to send {}", record.message)
            super().emit(record)

    handler = LibraryHandler()
    with handler.applicationbound():
        logbook.Logger("app").warning("one")
    outer, held = handler.records
    assert (outer.message, held.message) == ("one", "failed to send one")
    assert held.filename == __file__
    assert held.exception_message == "one"


def test_dropped_record_is_reported_once(capsys):
    library_logger = logbook.Logger("library")

    class LibraryHandler(logbook.TestHandler):
        def emit(self, record):
            library_logger.info("sent {}", record.message)
            super().emit(record)

    handler = LibraryHandler()
    with handler.applicationbound():
        logbook.Logger("app").warning("one")
        logbook.Logger("app").warning("two")
    assert [record.message for record in handler.records] == [
        "one",
        "sent one",
        "two",
        "sent two",
    ]
    assert capsys.readouterr().err == (
        "Logbook: LibraryHandler dropped a record from channel 'library' logged "
        "while emitting, to prevent an infinite loop. Exclude that channel from "
        "this handler (for example with a filter). Further drops by this handler "
        "will not be reported.\n"
    )


def test_record_logged_during_emit_to_unhashable_handler():
    library_logger = logbook.Logger("library")

    class LibraryHandler(logbook.TestHandler):
        def __eq__(self, other):
            return self is other

        def emit(self, record):
            if record.channel == "app":
                library_logger.info("sent {}", record.message)
            super().emit(record)

    handler = LibraryHandler()
    with handler.applicationbound():
        logbook.Logger("app").warning("one")
    assert [record.message for record in handler.records] == ["one", "sent one"]


def test_dropped_record_is_reported_once_by_wrapper_handler(capsys):
    """WrapperHandler forwards attribute writes to the handler it wraps, so a
    wrapper that drops records must still report only the first drop.
    """
    library_logger = logbook.Logger("library")

    class LibraryHandler(logbook.TestHandler):
        def emit(self, record):
            library_logger.info("sent {}", record.message)
            super().emit(record)

    class ForwardingHandler(logbook.WrapperHandler):
        def emit(self, record):
            self.handler.emit(record)

    handler = ForwardingHandler(LibraryHandler())
    with handler.applicationbound():
        logbook.Logger("app").warning("one")
        logbook.Logger("app").warning("two")
    assert capsys.readouterr().err.count("dropped a record") == 1


def test_interrupted_emit_drops_held_records():
    """A BaseException such as KeyboardInterrupt must not trigger emitting
    held records, which could block again on the interrupted operation.
    """
    library_logger = logbook.Logger("library")

    class InterruptedHandler(logbook.TestHandler):
        def emit(self, record):
            if record.channel == "app":
                library_logger.info("connecting")
                raise KeyboardInterrupt
            super().emit(record)

    handler = InterruptedHandler()
    with handler.applicationbound():
        with pytest.raises(KeyboardInterrupt):
            logbook.Logger("app").warning("one")
    assert handler.records == []


def test_record_logged_during_failed_emit_is_emitted():
    library_logger = logbook.Logger("library")

    class FailingHandler(logbook.TestHandler):
        def emit(self, record):
            if record.channel == "app":
                library_logger.warning("retrying {}", record.message)
                raise OSError("send failed")
            super().emit(record)

    handler = FailingHandler()
    with handler.applicationbound(), logbook.Flags(errors="raise"):
        with pytest.raises(OSError):
            logbook.Logger("app").warning("one")
    assert [record.message for record in handler.records] == ["retrying one"]


MULTIPROCESSING_QUEUE_LOGGING = """
import logging
import multiprocessing

import logbook
from logbook.compat import redirected_logging
from logbook.queues import MultiProcessingHandler

multiprocessing_logger = multiprocessing.get_logger()
multiprocessing_logger.setLevel(logging.DEBUG)
multiprocessing_logger.propagate = True
queue = multiprocessing.Queue(-1)
handler = MultiProcessingHandler(queue)
with redirected_logging(), handler.applicationbound():
    logbook.Logger("app").warning("one")
while queue.get(timeout=10)["msg"] != "one":
    pass
"""


def test_multi_processing_handler_logged_by_queue():
    """On the first put(), multiprocessing.Queue logs from the putting
    thread (holding the queue lock) and from the new feeder thread (which
    needs that lock to put its own record). If RedirectLoggingHandler held a
    lock, the two threads could acquire the locks in opposite orders and
    deadlock. Runs in a subprocess because a deadlock also hangs interpreter
    exit.
    """
    run_python("-c", MULTIPROCESSING_QUEUE_LOGGING)


def run_python(*args):
    with subprocess.Popen(
        [sys.executable, *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    ) as process:
        try:
            output = process.communicate(timeout=30)[0]
        except subprocess.TimeoutExpired:
            if sys.platform == "win32":
                process.kill()
            else:
                # Also kills the processes it started, such as
                # multiprocessing's resource tracker.
                os.killpg(process.pid, signal.SIGKILL)
            output = process.communicate()[0]
    assert process.returncode == 0, output


def run_fork_scenario(scenario, mode):
    run_python(str(Path(__file__).with_name("fork_locks.py")), scenario, mode)


requires_fork = pytest.mark.skipif(not hasattr(os, "fork"), reason="requires os.fork")


@requires_fork
@pytest.mark.parametrize(
    ("lock", "mode"),
    [
        ("handler", "native"),
        ("handler", "patched"),
        ("rate_limit", "native"),
        ("context_stack", "native"),
    ],
)
def test_lock_held_by_another_thread_at_fork(lock, mode):
    if mode != "native":
        pytest.importorskip("gevent")
    run_fork_scenario(lock, mode)

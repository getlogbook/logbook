import subprocess
import sys

import pytest

import logbook


def test_global_functions(activation_strategy):
    with activation_strategy(logbook.TestHandler()) as handler:
        logbook.debug("a debug message")
        logbook.info("an info message")
        logbook.warn("warning part 1")
        logbook.warning("warning part 2")
        logbook.notice("notice")
        logbook.error("an error")
        logbook.critical("pretty critical")
        logbook.log(logbook.CRITICAL, "critical too")

    assert handler.has_debug("a debug message")
    assert handler.has_info("an info message")
    assert handler.has_warning("warning part 1")
    assert handler.has_warning("warning part 2")
    assert handler.has_notice("notice")
    assert handler.has_error("an error")
    assert handler.has_critical("pretty critical")
    assert handler.has_critical("critical too")
    assert handler.records[0].channel == "Generic"
    assert handler.records[0].dispatcher is None


def test_log_level():
    handler = logbook.StreamHandler(sys.stdout, level=logbook.LogLevel.debug)
    assert handler.level == logbook.DEBUG
    assert logbook.LogLevel.parse(" error ") is logbook.LogLevel.error
    assert str(logbook.LogLevel.error) == "ERROR"
    for level in logbook.LogLevel:
        assert logbook.lookup_level(level) == getattr(logbook, level.name.upper())
    with pytest.raises(ValueError):
        logbook.LogLevel.parse("unknown")
    with pytest.raises(LookupError):
        logbook.lookup_level(" error ")


def test_level_lookup_failures():
    with pytest.raises(LookupError):
        logbook.get_level_name(37)
    with pytest.raises(LookupError):
        logbook.lookup_level("FOO")


IMPORT_LOGBOOK = """\
import sys

before = set(sys.modules)
import logbook

imported = set(sys.modules) - before
print(*imported)
"""


@pytest.mark.skipif(sys.version_info < (3, 15), reason="requires Python 3.15")
def test_import_defers_modules():
    result = subprocess.run(
        [sys.executable, "-c", IMPORT_LOGBOOK],
        capture_output=True,
        text=True,
        check=True,
    )
    imported = set(result.stdout.split())
    deferred = {"gzip", "hashlib", "math", "random", "ssl"}
    loaded = deferred & imported
    assert not loaded

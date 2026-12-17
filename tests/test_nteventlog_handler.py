import os

import pytest

import logbook

from .utils import require_module


@require_module("win32con")
@require_module("win32evtlog")
@require_module("win32evtlogutil")
@pytest.mark.skipif(
    os.environ.get("ENABLE_LOGBOOK_NTEVENTLOG_TESTS") is None,
    reason="Don't clutter NT Event Log unless enabled.",
)
@pytest.mark.flaky(reruns=5)
def test_nteventlog_handler():
    from win32con import (
        EVENTLOG_ERROR_TYPE,
        EVENTLOG_INFORMATION_TYPE,
        EVENTLOG_WARNING_TYPE,
    )
    from win32evtlog import (
        EVENTLOG_BACKWARDS_READ,
        EVENTLOG_SEQUENTIAL_READ,
        OpenEventLog,
        ReadEventLog,
    )
    from win32evtlogutil import SafeFormatMessage

    logger = logbook.Logger("Test Logger")

    with logbook.NTEventLogHandler("Logbook Test Suite"):
        logger.info("The info log message.")
        logger.warning("The warning log message.")
        logger.error("The error log message.")

    def iter_event_log(handle, flags, offset):
        while True:
            events = ReadEventLog(handle, flags, offset)
            yield from events
            if not events:
                break

    handle = OpenEventLog(None, "Application")
    flags = EVENTLOG_BACKWARDS_READ | EVENTLOG_SEQUENTIAL_READ

    for event in iter_event_log(handle, flags, 0):
        source = str(event.SourceName)
        if source == "Logbook Test Suite":
            message = SafeFormatMessage(event, "Application")
            if "Message Level: INFO" in message:
                assert "The info log message" in message
                assert event.EventType == EVENTLOG_INFORMATION_TYPE
            if "Message Level: WARNING" in message:
                assert "The warning log message" in message
                assert event.EventType == EVENTLOG_WARNING_TYPE
            if "Message Level: ERROR" in message:
                assert "The error log message" in message
                assert event.EventType == EVENTLOG_ERROR_TYPE


@require_module("pywintypes")
@require_module("win32evtlogutil")
@require_module("winerror")
def test_nteventlog_handler_registry_access_denied(monkeypatch):
    """Registering a source needs administrator rights, but logging to one
    that is already registered doesn't.
    """
    import pywintypes
    import win32evtlogutil
    import winerror

    calls = []

    def add_source_to_registry(*args):
        calls.append(args)
        raise pywintypes.error(
            winerror.ERROR_ACCESS_DENIED, "RegSetValueEx", "Access is denied."
        )

    monkeypatch.setattr(win32evtlogutil, "AddSourceToRegistry", add_source_to_registry)

    logbook.NTEventLogHandler("Logbook Test Suite")

    assert len(calls) == 1


@require_module("pywintypes")
@require_module("win32evtlogutil")
@require_module("winerror")
def test_nteventlog_handler_registry_error(monkeypatch):
    import pywintypes
    import win32evtlogutil
    import winerror

    def add_source_to_registry(*args):
        raise pywintypes.error(
            winerror.ERROR_INVALID_PARAMETER,
            "RegCreateKey",
            "The parameter is incorrect.",
        )

    monkeypatch.setattr(win32evtlogutil, "AddSourceToRegistry", add_source_to_registry)

    with pytest.raises(pywintypes.error):
        logbook.NTEventLogHandler("Logbook Test Suite")

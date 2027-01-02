"""
logbook.base
~~~~~~~~~~~~

Base implementation for logbook.

:copyright: (c) 2010 by Armin Ronacher, Georg Brandl.
:license: BSD, see LICENSE for more details.
"""

import copyreg
import os
import sys
import traceback
import warnings
from collections import defaultdict
from collections.abc import Mapping
from contextlib import suppress
from datetime import datetime, timezone
from importlib import import_module
from itertools import chain
from weakref import ref as weakref

from typing_extensions import deprecated

from logbook.concurrency import greenlet_get_ident, thread_get_ident, thread_get_name
from logbook.helpers import (
    cached_property,
    datetime_utcnow,
    parse_iso8601,
    to_safe_json,
)

_has_speedups = False
try:
    if os.environ.get("DISABLE_LOGBOOK_CEXT_AT_RUNTIME"):
        raise ImportError("Speedups disabled via DISABLE_LOGBOOK_CEXT_AT_RUNTIME")

    from logbook._speedups import (
        ContextStackManager,
        StackedObject,
        group_reflected_property,
    )

    _has_speedups = True
except ImportError:
    from logbook._fallback import (
        ContextStackManager,
        StackedObject,
        group_reflected_property,
    )

_datetime_factory = datetime_utcnow
_datetime_mode = "utc"
_datetime_tzinfo = None


def _record_time_to_utc(value):
    """Return a record time as an aware datetime in UTC.

    A naive time is local time after ``set_datetime_format("local")`` and UTC
    otherwise.
    """
    if value.utcoffset() is not None or _datetime_mode == "local":
        return value.astimezone(timezone.utc)
    return value.replace(tzinfo=timezone.utc)


def _record_time_from_utc(value):
    """Return an aware UTC datetime in the form record times take under the
    current set_datetime_format(): naive UTC, naive local time, or aware in
    the factory's zone. A factory's fixed offset other than UTC gives aware
    local time.
    """
    if _datetime_mode == "local":
        # fromtimestamp preserves fold. A float timestamp can't hold every
        # microsecond, so convert whole seconds and keep value's microseconds.
        local = datetime.fromtimestamp(value.replace(microsecond=0).timestamp())
        return local.replace(microsecond=value.microsecond)
    if _datetime_mode == "aware":
        return value.astimezone(_datetime_tzinfo)
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def set_datetime_format(datetime_format):
    """
    Set the format for the datetime objects created, which are then
    made available as the :py:attr:`LogRecord.time` attribute of
    :py:class:`LogRecord` instances.

    .. deprecated:: 1.11
       Passing ``"utc"`` (the default) or a callable that returns naive
       datetimes emits a :py:exc:`DeprecationWarning`.

    :param datetime_format: Indicates how to generate datetime objects.

    Possible values are:

         "utc"
             :py:attr:`LogRecord.time` will be a datetime in UTC time zone
             (but not time zone aware)
         "local"
             :py:attr:`LogRecord.time` will be a datetime in local time zone
             (but not time zone aware)
         A `callable` returning time zone aware datetime instances
            :py:attr:`LogRecord.time` will be a datetime created by
            :py:obj:`datetime_format`.  Callables returning naive
            datetimes are not supported.

    This function defaults to creating datetime objects in UTC time,
    using :func:`datetime.utcnow`,
    so that logbook logs all times in UTC time by default.  This is
    recommended in case you have multiple software modules or
    instances running in different servers in different time zones, as
    it makes it simple and less error prone to correlate logging
    across the different servers.

    On the other hand if all your software modules are running in the
    same time zone and you have to correlate logging with third party
    modules already logging in local time, it can be more convenient
    to have logbook logging to local time instead of UTC.  Local time
    logging can be enabled like this::

       import logbook
       from datetime import datetime

       logbook.set_datetime_format("local")

    Other uses rely on your supplied :py:obj:`datetime_format`.
    Using `pytz <https://pypi.org/project/pytz>`_ for example::

        from datetime import datetime
        import logbook
        import pytz


        def utc_tz():
            return datetime.now(tz=pytz.utc)


        logbook.set_datetime_format(utc_tz)
    """
    global _datetime_factory, _datetime_mode, _datetime_tzinfo
    tzinfo = None
    if datetime_format == "utc":
        warnings.warn(
            "set_datetime_format('utc') is deprecated. It is the default, so "
            "remove the call.",
            DeprecationWarning,
            stacklevel=2,
        )
        factory, mode = datetime_utcnow, "utc"
    elif datetime_format == "local":
        factory, mode = datetime.now, "local"
    elif callable(datetime_format):
        inst = datetime_format()
        if not isinstance(inst, datetime):
            raise ValueError(
                "Invalid callable value, valid callable "  # noqa: UP031
                "should return datetime.datetime instances, "
                "not %r" % (type(inst),)
            )
        factory, tzinfo = datetime_format, inst.tzinfo
        if inst.utcoffset() is None:
            warnings.warn(
                "set_datetime_format() with a callable that returns naive "
                "datetimes is deprecated. Return aware datetimes instead.",
                DeprecationWarning,
                stacklevel=2,
            )
            mode = "utc"
        else:
            mode = "aware"
    else:
        raise ValueError(
            "Invalid value %r.  Valid values are 'utc' and "  # noqa: UP031
            "'local'." % (datetime_format,)
        )
    if isinstance(tzinfo, timezone) and tzinfo != timezone.utc:
        # A fixed offset, as from datetime.now().astimezone(), goes stale at
        # the next DST change, so use local time instead.
        tzinfo = None
    _datetime_factory, _datetime_mode, _datetime_tzinfo = factory, mode, tzinfo


# make sure to sync these up with _speedups.pyx
CRITICAL = 15
ERROR = 14
WARNING = 13
NOTICE = 12
INFO = 11
DEBUG = 10
TRACE = 9
NOTSET = 0

_level_names = {
    CRITICAL: "CRITICAL",
    ERROR: "ERROR",
    WARNING: "WARNING",
    NOTICE: "NOTICE",
    INFO: "INFO",
    DEBUG: "DEBUG",
    TRACE: "TRACE",
    NOTSET: "NOTSET",
}
_reverse_level_names = {v: k for (k, v) in _level_names.items()}
_missing = object()


def level_name_property():
    """Returns a property that reflects the level as name from
    the internal level attribute.
    """

    @property
    def level_name(self):
        """The level as unicode string"""
        return get_level_name(self.level)

    @level_name.setter
    def level_name(self, level):
        self.level = lookup_level(level)

    return level_name


def lookup_level(level):
    """Return the integer representation of a logging level."""
    if isinstance(level, int):
        return level
    try:
        return _reverse_level_names[level]
    except KeyError:
        raise LookupError("unknown level name %s" % level)  # noqa: UP031


def get_level_name(level):
    """Return the textual representation of logging level 'level'."""
    try:
        return _level_names[level]
    except KeyError:
        raise LookupError("unknown level")


class _ExceptionCatcher:
    """Helper for exception caught blocks."""

    def __init__(self, logger, args, kwargs):
        self.logger = logger
        self.args = args
        self.kwargs = kwargs

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, tb):
        if exc_type is not None:
            kwargs = self.kwargs.copy()
            kwargs["exc_info"] = (exc_type, exc_value, tb)
            self.logger.exception(*self.args, **kwargs)
        return True


class _ContextBound:
    def __init__(self, obj):
        self.__obj = obj

    def __enter__(self):
        self.__obj.push_context()
        return self.__obj

    def __exit__(self, exc_type, exc_value, tb):
        self.__obj.pop_context()


class ContextObject(StackedObject):
    """An object that can be bound to a context.  It is managed by the
    :class:`ContextStackManager`"""

    #: subclasses have to instantiate a :class:`ContextStackManager`
    #: object on this attribute which is then shared for all the
    #: subclasses of it.
    stack_manager = None

    @deprecated("Use push_context instead")
    def push_greenlet(self):
        """Pushes the context object to the greenlet stack.

        .. deprecated:: 1.9
           Use :meth:`push_context` instead.
        """
        self.stack_manager.push_context(self)

    @deprecated("Use pop_context instead")
    def pop_greenlet(self):
        """Pops the context object from the stack.

        .. deprecated:: 1.9
           Use :meth:`pop_context` instead.
        """
        popped = self.stack_manager.pop_context()
        assert popped is self, "popped unexpected object"

    def push_context(self):
        """Pushes the context object to the context stack."""
        self.stack_manager.push_context(self)

    def pop_context(self):
        """Pops the context object from the stack."""
        popped = self.stack_manager.pop_context()
        assert popped is self, "popped unexpected object"

    @deprecated("Use push_context instead")
    def push_thread(self):
        """Pushes the context object to the thread stack.

        .. deprecated:: 1.9
           Use :meth:`push_context` instead.
        """
        self.stack_manager.push_context(self)

    @deprecated("Use pop_context instead")
    def pop_thread(self):
        """Pops the context object from the stack.

        .. deprecated:: 1.9
           Use :meth:`pop_context` instead.
        """
        popped = self.stack_manager.pop_context()
        assert popped is self, "popped unexpected object"

    def push_application(self):
        """Pushes the context object to the application stack."""
        self.stack_manager.push_application(self)

    def pop_application(self):
        """Pops the context object from the stack."""
        popped = self.stack_manager.pop_application()
        assert popped is self, "popped unexpected object"

    @deprecated(
        "`with obj.greenletbound()` is deprecated, "
        "use `with obj.contextbound()` instead"
    )
    def greenletbound(self):
        return _ContextBound(self)

    def contextbound(self):
        """Can be used in combination with the `with` statement to
        execute code while the object is bound to the context.

        Use it for a handler that outlives the block, such as one bound for
        each request, and close the handler when you are done with it.
        ``with handler:`` closes the handler at the end of the block.
        """
        return _ContextBound(self)

    @deprecated(
        "`with obj.threadbound()` is deprecated, use `with obj.contextbound()` instead"
    )
    def threadbound(self):
        return _ContextBound(self)


class NestedSetup(StackedObject):
    """A nested setup can be used to configure multiple handlers
    and processors at once.
    """

    def __init__(self, objects=None):
        self.objects = list(objects or ())

    @classmethod
    def from_dict(cls, config):
        """Create a setup from a configuration mapping.

        The optional ``objects`` key contains a list of mappings, in the
        same order as the objects passed to the constructor. Each mapping
        has a ``class`` key containing a :class:`ContextObject` subclass
        or its fully qualified name, such as ``"logbook.StderrHandler"``.
        Remaining keys are passed unchanged as keyword arguments.

        This does not bind the setup to a stack. Use the returned setup as
        a context manager or call :meth:`push_application` explicitly.
        The input mappings are not modified.

        Only load trusted configurations: resolving classes imports Python
        modules and constructing them can execute arbitrary code.

        See :ref:`configuration-from-dictionaries` for dictionary and file
        examples.
        """
        if not isinstance(config, Mapping):
            raise TypeError("config must be a mapping")
        unknown_keys = config.keys() - {"objects"}
        if unknown_keys:
            raise ValueError(f"unknown configuration key: {next(iter(unknown_keys))!r}")
        specs = config.get("objects", [])
        if not isinstance(specs, (list, tuple)):
            raise TypeError("objects must be a list or tuple")

        constructors = []
        for index, spec in enumerate(specs):
            if not isinstance(spec, Mapping):
                raise TypeError(f"objects[{index}] must be a mapping")
            kwargs = dict(spec)
            if "class" not in kwargs:
                raise ValueError(f"objects[{index}] is missing 'class'")
            object_class = kwargs.pop("class")
            if isinstance(object_class, str):
                module_name, separator, class_name = object_class.rpartition(".")
                if not separator or not module_name or not class_name:
                    raise ValueError(
                        f"objects[{index}].class must be a fully qualified name"
                    )
                object_class = getattr(import_module(module_name), class_name)
            if not isinstance(object_class, type) or not issubclass(
                object_class, ContextObject
            ):
                raise TypeError(
                    f"objects[{index}].class must be a ContextObject subclass"
                )
            constructors.append((object_class, kwargs))

        objects = []
        try:
            for object_class, kwargs in constructors:
                objects.append(object_class(**kwargs))
            return cls(objects)
        except BaseException:
            # A later constructor may fail after a handler has opened a file.
            # Preserve that error even if closing one of the handlers fails.
            for obj in reversed(objects):
                with suppress(Exception):
                    close = getattr(obj, "close", None)
                    if close is not None:
                        close()
            raise

    def push_application(self):
        for obj in self.objects:
            obj.push_application()

    def pop_application(self):
        for obj in reversed(self.objects):
            obj.pop_application()

    @deprecated("Use push_context instead")
    def push_thread(self):
        for obj in self.objects:
            obj.push_context()

    @deprecated("Use pop_context instead")
    def pop_thread(self):
        for obj in reversed(self.objects):
            obj.pop_context()

    @deprecated("Use push_context instead")
    def push_greenlet(self):
        for obj in self.objects:
            obj.push_context()

    @deprecated("Use pop_context instead")
    def pop_greenlet(self):
        for obj in reversed(self.objects):
            obj.pop_context()

    def push_context(self):
        for obj in self.objects:
            obj.push_context()

    def pop_context(self):
        for obj in reversed(self.objects):
            obj.pop_context()

    @deprecated(
        "`with obj.greenletbound()` is deprecated, "
        "use `with obj.contextbound()` instead"
    )
    def greenletbound(self):
        return _ContextBound(self)

    def contextbound(self):
        """Can be used in combination with the `with` statement to
        execute code while the objects are bound to the context.
        """
        return _ContextBound(self)

    @deprecated(
        "`with obj.threadbound()` is deprecated, use `with obj.contextbound()` instead"
    )
    def threadbound(self):
        return _ContextBound(self)


class Processor(ContextObject):
    """Can be pushed to a stack to inject additional information into
    a log record as necessary::

        def inject_ip(record):
            record.extra["ip"] = "127.0.0.1"


        with Processor(inject_ip):
            ...
    """

    stack_manager = ContextStackManager()

    def __init__(self, callback=None):
        #: the callback that was passed to the constructor
        self.callback = callback

    def process(self, record):
        """Called with the log record that should be overridden.  The default
        implementation calls :attr:`callback` if it is not `None`.
        """
        if self.callback is not None:
            self.callback(record)


class _InheritedType:
    __slots__ = ()

    def __repr__(self):
        return "Inherit"

    def __reduce__(self):
        return "Inherit"


Inherit = _InheritedType()


class Flags(ContextObject):
    """Allows flags to be pushed on a flag stack.  Currently two flags
    are available:

    `errors`
        Can be set to override the current error behaviour.  This value is
        used when logging calls fail.  The default behaviour is spitting
        out the stacktrace to stderr but this can be overridden:

        =================== ==========================================
        ``'silent'``        fail silently
        ``'raise'``         raise a catchable exception
        ``'print'``         print the stacktrace to stderr (default)
        =================== ==========================================

    `introspection`
        Can be used to disable frame introspection.  This can give a
        speedup on production systems if you are using a JIT compiled
        Python interpreter such as pypy.  The default is `True`.

        Note that the default setup of some of the handler (mail for
        instance) includes frame dependent information which will
        not be available when introspection is disabled.

    Example usage::

        with Flags(errors="silent"):
            ...
    """

    stack_manager = ContextStackManager()

    def __init__(self, **flags):
        self.__dict__.update(flags)

    @staticmethod
    def get_flag(flag, default=None):
        """Looks up the current value of a specific flag."""
        for flags in Flags.stack_manager.iter_context_objects():
            val = getattr(flags, flag, Inherit)
            if val is not Inherit:
                return val
        return default


def _create_log_record(cls, dict):
    """Extra function for reduce because on Python 3 unbound methods
    can no longer be pickled.
    """
    return cls.from_dict(dict)


class LogRecord:
    """A LogRecord instance represents an event being logged.

    LogRecord instances are created every time something is logged. They
    contain all the information pertinent to the event being logged. The
    main information passed in is in msg and args
    """

    # Tuples: threads iterating a shared set contend on free-threaded builds.
    _pullable_information = (
        "func_name",
        "module",
        "filename",
        "lineno",
        "process_name",
        "thread",
        "thread_name",
        "greenlet",
        "formatted_exception",
        "message",
        "exception_name",
        "exception_message",
    )
    _noned_on_close = ("exc_info", "frame", "calling_frame")

    #: can be overriden by a handler to not close the record.  This could
    #: lead to memory leaks so it should be used carefully.
    keep_open = False

    #: the time of the log record creation as :class:`datetime.datetime`
    #: object.  This information is unavailable until the record was
    #: heavy initialized.
    time = None

    #: a flag that is `True` if the log record is heavy initialized which
    #: is not the case by default.
    heavy_initialized = False

    #: a flag that is `True` when heavy initialization is no longer possible
    late = False

    #: a flag that is `True` when all the information was pulled from the
    #: information that becomes unavailable on close.
    information_pulled = False

    def __init__(
        self,
        channel,
        level,
        msg,
        args=None,
        kwargs=None,
        exc_info=None,
        extra=None,
        frame=None,
        dispatcher=None,
        frame_correction=0,
    ):
        #: the name of the logger that created it or any other textual
        #: channel description.  This is a descriptive name and can be
        #: used for filtering.
        self.channel = channel
        #: The message of the log record as new-style format string.
        self.msg = msg
        #: the positional arguments for the format string.
        self.args = args or ()
        #: the keyword arguments for the format string.
        self.kwargs = kwargs or {}
        #: the level of the log record as integer.
        self.level = level
        #: optional exception information.  If set, this is a tuple in the
        #: form ``(exc_type, exc_value, tb)`` as returned by
        #: :func:`sys.exc_info`.
        #: This parameter can also be ``True``, which would cause the exception
        #: info tuple to be fetched for you.
        if not exc_info:
            # this is a special case where exc_info=False can be passed in
            # theory, and it should be the same as exc_info=None
            exc_info = None
        self.exc_info = exc_info
        #: optional extra information as dictionary.  This is the place
        #: where custom log processors can attach custom context sensitive
        #: data.

        self.extra = defaultdict(str, extra or ())
        #: If available, optionally the interpreter frame that pulled the
        #: heavy init.  This usually points to somewhere in the dispatcher.
        #: Might not be available for all calls and is removed when the log
        #: record is closed.
        self.frame = frame
        #: A positive integer telling the number of frames to go back from
        #: the frame which triggered the log entry. This is mainly useful
        #: for decorators that want to show that the log was emitted from
        #: form the function they decorate
        self.frame_correction = frame_correction
        #: the PID of the current process
        self.process = None
        if dispatcher is not None:
            dispatcher = weakref(dispatcher)
        self._dispatcher = dispatcher

    def heavy_init(self):
        """Does the heavy initialization that could be expensive.  This must
        not be called from a higher stack level than when the log record was
        created and the later the initialization happens, the more off the
        date information will be for example.

        This is internally used by the record dispatching system and usually
        something not to worry about.
        """
        if self.heavy_initialized:
            return
        assert not self.late, "heavy init is no longer possible"
        self.heavy_initialized = True
        self.process = os.getpid()
        self.time = _datetime_factory()
        if self.frame is None and Flags.get_flag("introspection", True):
            self.frame = sys._getframe(1)
        if self.exc_info is True:
            self.exc_info = sys.exc_info()
        if isinstance(self.exc_info, BaseException):
            self.exc_info = (
                type(self.exc_info),
                self.exc_info,
                self.exc_info.__traceback__,
            )

    def pull_information(self):
        """A helper function that pulls all frame-related information into
        the object so that this information is available after the log
        record was closed.
        """
        if self.information_pulled:
            return
        # due to how cached_property is implemented, the attribute access
        # has the side effect of caching the attribute on the instance of
        # the class.
        for key in self._pullable_information:
            getattr(self, key)
        self.information_pulled = True

    def close(self):
        """Closes the log record.  This will set the frame and calling
        frame to `None` and frame-related information will no longer be
        available unless it was pulled in first (:meth:`pull_information`).
        This makes a log record safe for pickling and will clean up
        memory that might be still referenced by the frames.
        """
        for key in self._noned_on_close:
            setattr(self, key, None)
        self.late = True

    def __reduce_ex__(self, protocol):
        return _create_log_record, (type(self), self.to_dict())

    def to_dict(self, json_safe=False):
        """Exports the log record into a dictionary without the information
        that cannot be safely serialized like interpreter frames and
        tracebacks.
        """
        self.pull_information()
        rv = {}
        for key, value in self.__dict__.items():
            if key[:1] != "_" and key not in self._noned_on_close:
                rv[key] = value
        # the extra dict is exported as regular dict
        rv["extra"] = dict(rv["extra"])
        if json_safe:
            if isinstance(rv.get("time"), datetime):
                rv["time"] = _record_time_to_utc(rv["time"]).replace(tzinfo=None)
            return to_safe_json(rv)
        return rv

    @classmethod
    def from_dict(cls, d):
        """Creates a log record from an exported dictionary.  This also
        supports JSON exported dictionaries.
        """
        rv = object.__new__(cls)
        rv.update_from_dict(d)
        return rv

    def update_from_dict(self, d):
        """Like the :meth:`from_dict` classmethod, but will update the
        instance in place.  Helpful for constructors.
        """
        self.__dict__.update(d)
        for key in self._noned_on_close:
            setattr(self, key, None)
        self._information_pulled = True
        self._channel = None
        if isinstance(self.time, str):
            utc = parse_iso8601(self.time).replace(tzinfo=timezone.utc)
            self.time = _record_time_from_utc(utc)

        self.extra = defaultdict(str, self.extra)
        return self

    def _format_message(self, msg, *args, **kwargs):
        """Called if the record's message needs to be formatted.
        Subclasses can implement their own formatting.
        """
        return msg.format(*args, **kwargs)

    @cached_property
    def message(self):
        """The formatted message."""
        if not (self.args or self.kwargs):
            return self.msg
        try:
            try:
                return self._format_message(self.msg, *self.args, **self.kwargs)
            except UnicodeDecodeError:
                # Assume an unicode message but mixed-up args
                msg = self.msg.encode("utf-8", "replace")
                return self._format_message(msg, *self.args, **self.kwargs)
            except (UnicodeEncodeError, AttributeError):
                # we catch AttributeError since if msg is bytes,
                # it won't have the 'format' method
                if sys.exc_info()[0] is AttributeError and not isinstance(
                    self.msg, bytes
                ):
                    # this is not the case we thought it is...
                    raise
                # Assume encoded message with unicode args.
                # The assumption of utf8 as input encoding is just a guess,
                # but this codepath is unlikely (if the message is a constant
                # string in the caller's source file)
                msg = self.msg.decode("utf-8", "replace")
                return self._format_message(msg, *self.args, **self.kwargs)

        except Exception:  # noqa: BLE001
            # this obviously will not give a proper error message if the
            # information was not pulled and the log record no longer has
            # access to the frame.  But there is not much we can do about
            # that.
            e = sys.exc_info()[1]
            errormsg = (
                "Could not format message with provided "
                f"arguments: {e}\n  msg={self.msg!r}\n  "
                f"args={self.args!r} \n  kwargs={self.kwargs!r}.\n"
                f"Happened in file {self.filename}, line {self.lineno}"
            )
            raise TypeError(errormsg)

    level_name = level_name_property()

    @cached_property
    def calling_frame(self):
        """The frame in which the record has been created.  This only
        exists for as long the log record is not closed.
        """
        frm = self.frame
        globs = globals()
        while frm is not None and frm.f_globals is globs:
            frm = frm.f_back

        for _ in range(self.frame_correction):
            if frm is None:
                break

            frm = frm.f_back

        return frm

    @cached_property
    def func_name(self):
        """The name of the function that triggered the log call if
        available.  Requires a frame or that :meth:`pull_information`
        was called before.
        """
        cf = self.calling_frame
        if cf is not None:
            return cf.f_code.co_name

    @cached_property
    def module(self):
        """The name of the module that triggered the log call if
        available.  Requires a frame or that :meth:`pull_information`
        was called before.
        """
        cf = self.calling_frame
        if cf is not None:
            return cf.f_globals.get("__name__")

    @cached_property
    def filename(self):
        """The filename of the module in which the record has been created.
        Requires a frame or that :meth:`pull_information` was called before.
        """
        cf = self.calling_frame
        if cf is not None:
            fn = cf.f_code.co_filename
            if fn[:1] == "<" and fn[-1:] == ">":
                return fn
            return os.path.abspath(fn)

    @cached_property
    def lineno(self):
        """The line number of the file in which the record has been created.
        Requires a frame or that :meth:`pull_information` was called before.
        """
        cf = self.calling_frame
        if cf is not None:
            return cf.f_lineno

    @cached_property
    def greenlet(self):
        """The ident of the greenlet.  This is evaluated late and means that
        if the log record is passed to another greenlet,
        :meth:`pull_information` was called in the old greenlet.
        """
        return greenlet_get_ident()

    @cached_property
    def thread(self):
        """The ident of the thread.  This is evaluated late and means that
        if the log record is passed to another thread, :meth:`pull_information`
        was called in the old thread.
        """
        return thread_get_ident()

    @cached_property
    def thread_name(self):
        """The name of the thread.  This is evaluated late and means that
        if the log record is passed to another thread, :meth:`pull_information`
        was called in the old thread.
        """
        return thread_get_name()

    @cached_property
    def process_name(self):
        """The name of the process in which the record has been created."""
        # Errors may occur if multiprocessing has not finished loading
        # yet - e.g. if a custom import hook causes third-party code
        # to run when multiprocessing calls import. See issue 8200
        # for an example
        mp = sys.modules.get("multiprocessing")
        if mp is not None:  # pragma: no cover
            try:
                return mp.current_process().name
            except Exception:  # noqa: BLE001, S110
                pass

    @cached_property
    def formatted_exception(self):
        """The formatted exception which caused this record to be created
        in case there was any.
        """
        if self.exc_info is not None and self.exc_info != (None, None, None):
            rv = "".join(traceback.format_exception(*self.exc_info))
            return rv.rstrip()

    @cached_property
    def exception_name(self):
        """The name of the exception."""
        if self.exc_info is not None and self.exc_info != (None, None, None):
            cls = self.exc_info[0]
            return cls.__module__ + "." + cls.__name__

    @property
    def exception_shortname(self):
        """An abbreviated exception name (no import path)"""
        return self.exception_name.rsplit(".")[-1]

    @cached_property
    def exception_message(self):
        """The message of the exception."""
        if self.exc_info is not None and self.exc_info != (None, None, None):
            val = self.exc_info[1]
            try:
                return str(val)
            except Exception:  # noqa: BLE001
                return "<exception str() failed>"

    @property
    def dispatcher(self):
        """The dispatcher that created the log record.  Might not exist because
        a log record does not have to be created from a logger or other
        dispatcher to be handled by logbook.  If this is set, it will point to
        an object that implements the :class:`~logbook.base.RecordDispatcher`
        interface.
        """
        if self._dispatcher is not None:
            return self._dispatcher()


class LoggerMixin:
    """This mixin class defines and implements the "usual" logger
    interface (i.e. the descriptive logging functions).

    Classes using this mixin have to implement a :meth:`!handle` method which
    takes a :class:`~logbook.LogRecord` and passes it along.
    """

    #: The name of the minimium logging level required for records to be
    #: created.
    level_name = level_name_property()

    def trace(self, *args, **kwargs):
        """Logs a :class:`~logbook.LogRecord` with the level set
        to :data:`~logbook.TRACE`.
        """
        if not self.disabled and TRACE >= self.level:
            self._log(TRACE, args, kwargs)

    def debug(self, *args, **kwargs):
        """Logs a :class:`~logbook.LogRecord` with the level set
        to :data:`~logbook.DEBUG`.
        """
        if not self.disabled and DEBUG >= self.level:
            self._log(DEBUG, args, kwargs)

    def info(self, *args, **kwargs):
        """Logs a :class:`~logbook.LogRecord` with the level set
        to :data:`~logbook.INFO`.
        """
        if not self.disabled and INFO >= self.level:
            self._log(INFO, args, kwargs)

    @deprecated("Use warning instead")
    def warn(self, *args, **kwargs):
        """Alias for :meth:`warning`.

        .. deprecated:: 1.9
           Use :meth:`warning` instead.
        """
        return self.warning(*args, **kwargs)

    def warning(self, *args, **kwargs):
        """Logs a :class:`~logbook.LogRecord` with the level set
        to :data:`~logbook.WARNING`.
        """
        if not self.disabled and WARNING >= self.level:
            self._log(WARNING, args, kwargs)

    def notice(self, *args, **kwargs):
        """Logs a :class:`~logbook.LogRecord` with the level set
        to :data:`~logbook.NOTICE`.
        """
        if not self.disabled and NOTICE >= self.level:
            self._log(NOTICE, args, kwargs)

    def error(self, *args, **kwargs):
        """Logs a :class:`~logbook.LogRecord` with the level set
        to :data:`~logbook.ERROR`.
        """
        if not self.disabled and ERROR >= self.level:
            self._log(ERROR, args, kwargs)

    def exception(self, *args, **kwargs):
        """Works exactly like :meth:`error` just that the message
        is optional and exception information is recorded.
        """
        if self.disabled or ERROR < self.level:
            return
        if not args:
            args = ("Uncaught exception occurred",)
        if "exc_info" not in kwargs:
            exc_info = sys.exc_info()
            assert exc_info[0] is not None, "no exception occurred"
            kwargs.setdefault("exc_info", sys.exc_info())
        return self.error(*args, **kwargs)

    def critical(self, *args, **kwargs):
        """Logs a :class:`~logbook.LogRecord` with the level set
        to :data:`~logbook.CRITICAL`.
        """
        if not self.disabled and CRITICAL >= self.level:
            self._log(CRITICAL, args, kwargs)

    def log(self, level, *args, **kwargs):
        """Logs a :class:`~logbook.LogRecord` with the level set
        to the `level` parameter.  Because custom levels are not
        supported by logbook, this method is mainly used to avoid
        the use of reflection (e.g.: :func:`getattr`) for programmatic
        logging.
        """
        level = lookup_level(level)
        if level >= self.level:
            self._log(level, args, kwargs)

    def catch_exceptions(self, *args, **kwargs):
        """A context manager that catches exceptions and calls
        :meth:`exception` for exceptions caught that way.  Example:

        .. code-block:: python

            with logger.catch_exceptions():
                execute_code_that_might_fail()
        """
        if not args:
            args = ("Uncaught exception occurred",)
        return _ExceptionCatcher(self, args, kwargs)

    def _log(self, level, args, kwargs):
        exc_info = kwargs.pop("exc_info", None)
        extra = kwargs.pop("extra", None)
        frame_correction = kwargs.pop("frame_correction", 0)
        self.make_record_and_handle(
            level, args[0], args[1:], kwargs, exc_info, extra, frame_correction
        )


class RecordDispatcher:
    """A record dispatcher is the internal base class that implements
    the logic used by the :class:`~logbook.Logger`.
    """

    #: If this is set to `True` the dispatcher information will be suppressed
    #: for log records emitted from this logger.
    suppress_dispatcher = False

    #: Weak reference to self given to each record, built on first use.
    _self_ref = None

    def __init__(self, name=None, level=NOTSET):
        #: the name of the record dispatcher
        self.name = name
        #: list of handlers specific for this record dispatcher
        self.handlers = []
        #: optionally the name of the group this logger belongs to
        self.group = None
        #: the level of the record dispatcher as integer
        self.level = level

    disabled = group_reflected_property(False)
    level = group_reflected_property(NOTSET, fallback=NOTSET)

    def enable(self):
        """Convenience method to enable this logger.

        :raises AttributeError: The disabled property is read-only, typically
                                because it was overridden in a subclass.

        .. versionadded:: 1.0
        """
        try:
            self.disabled = False
        except AttributeError:
            raise AttributeError("The disabled property is read-only.")

    def disable(self):
        """Convenience method to disable this logger.

        :raises AttributeError: The disabled property is read-only, typically
                                because it was overridden in a subclass.

        .. versionadded:: 1.0
        """
        try:
            self.disabled = True
        except AttributeError:
            raise AttributeError("The disabled property is read-only.")

    def handle(self, record):
        """Call the handlers for the specified record.  This is
        invoked automatically when a record should be handled.
        The default implementation checks if the dispatcher is disabled
        and if the record level is greater than the level of the
        record dispatcher.  In that case it will call the handlers
        (:meth:`call_handlers`).
        """
        if not self.disabled and record.level >= self.level:
            self.call_handlers(record)

    def __getstate__(self):
        slots = {}
        getstate = getattr(object, "__getstate__", None)
        if getstate is not None:
            state = getstate(self)
            if isinstance(state, tuple):
                state, slots = state
        else:
            # Python < 3.11 has no object.__getstate__.
            state = self.__dict__
            for name in copyreg._slotnames(type(self)):
                try:
                    slots[name] = getattr(self, name)
                except AttributeError:
                    pass

        # Weak references can't be pickled; copy the dict before dropping it.
        if state is not None:
            state = state.copy()
            state.pop("_self_ref", None)
        slots.pop("_self_ref", None)
        if slots:
            return state, slots
        return state

    def make_record_and_handle(
        self, level, msg, args, kwargs, exc_info, extra, frame_correction
    ):
        """Creates a record from some given arguments and heads it
        over to the handling system.
        """
        # The channel information can be useful for some use cases which is
        # why we keep it on there.  The log record however internally will
        # only store a weak reference to the channel, so it might disappear
        # from one instruction to the other.  It will also disappear when
        # a log record is transmitted to another process etc.
        record = LogRecord(
            self.name,
            level,
            msg,
            args,
            kwargs,
            exc_info,
            extra,
            None,
            None,
            frame_correction,
        )

        if not self.suppress_dispatcher:
            # weakref(self) takes a lock on free-threaded builds, so reuse one.
            ref = self._self_ref
            if ref is None:
                ref = self._self_ref = weakref(self)
            record._dispatcher = ref

        # after handling the log record is closed which will remove some
        # referenes that would require a GC run on cpython.  This includes
        # the current stack frame, exception information.  However there are
        # some use cases in keeping the records open for a little longer.
        # For example the test handler keeps log records open until the
        # test handler is closed to allow assertions based on stack frames
        # and exception information.
        try:
            self.handle(record)
        finally:
            record.late = True
            if not record.keep_open:
                record.close()

    def call_handlers(self, record):
        """Pass a record to all relevant handlers in the following
        order:

        -   per-dispatcher handlers are handled first
        -   afterwards all the current context handlers in the
            order they were pushed

        Before the first handler is invoked, the record is processed
        (:meth:`process_record`).
        """
        # for performance reasons records are only heavy initialized
        # and processed if at least one of the handlers has a higher
        # level than the record and that handler is not a black hole.
        record_initialized = False

        # Both logger attached handlers as well as context specific
        # handlers are handled one after another.  The latter also
        # include global handlers.
        for handler in chain(
            self.handlers, Handler.stack_manager.iter_context_objects()
        ):
            # skip records that this handler is not interested in based
            # on the record and handler level or in case this method was
            # overridden on some custom logic.
            if not handler.should_handle(record):
                continue

            # first case of blackhole (without filter).
            # this should discard all further processing and
            # we don't have to heavy_init to know that...
            if handler.filter is None and handler.blackhole:
                break

            # we are about to handle the record.  If it was not yet
            # processed by context-specific record processors we
            # have to do that now and remeber that we processed
            # the record already.
            if not record_initialized:
                record.heavy_init()
                self.process_record(record)
                record_initialized = True

            # a filter can still veto the handling of the record.  This
            # however is already operating on an initialized and processed
            # record.  The impact is that filters are slower than the
            # handler's should_handle function in case there is no default
            # handler that would handle the record (delayed init).
            if handler.filter is not None and not handler.filter(record, handler):
                continue

            # We might have a filter, so now that we know we *should* handle
            # this record, we should consider the case of us being a black hole...
            if handler.blackhole:
                break

            # handle the record.  If the record was handled and
            # the record is not bubbling we can abort now.
            if handler.handle(record) and not handler.bubble:
                break

    def process_record(self, record):
        """Processes the record with all context specific processors.  This
        can be overriden to also inject additional information as necessary
        that can be provided by this record dispatcher.
        """
        if self.group is not None:
            self.group.process_record(record)
        for processor in Processor.stack_manager.iter_context_objects():
            processor.process(record)


class Logger(RecordDispatcher, LoggerMixin):
    """Instances of the Logger class represent a single logging channel.
    A "logging channel" indicates an area of an application. Exactly
    how an "area" is defined is up to the application developer.

    Names used by logbook should be descriptive and are intended for user
    display, not for filtering.  Filtering should happen based on the
    context information instead.

    A logger internally is a subclass of a
    :class:`~logbook.base.RecordDispatcher` that implements the actual
    logic.  If you want to implement a custom logger class, have a look
    at the interface of that class as well.
    """


class LoggerGroup:
    """A LoggerGroup represents a group of loggers.  It cannot emit log
    messages on its own but it can be used to set the disabled flag and
    log level of all loggers in the group.

    Furthermore the :meth:`process_record` method of the group is called
    by any logger in the group which by default calls into the
    :attr:`processor` callback function.
    """

    def __init__(self, loggers=None, level=NOTSET, processor=None):
        #: a list of all loggers on the logger group.  Use the
        #: :meth:`add_logger` and :meth:`remove_logger` methods to add
        #: or remove loggers from this list.
        self.loggers = []
        if loggers is not None:
            for logger in loggers:
                self.add_logger(logger)

        #: the level of the group.  This is reflected to the loggers
        #: in the group unless they overrode the setting.
        self.level = lookup_level(level)
        #: the disabled flag for all loggers in the group, unless
        #: the loggers overrode the setting.
        self.disabled = False
        #: an optional callback function that is executed to process
        #: the log records of all loggers in the group.
        self.processor = processor

    def add_logger(self, logger):
        """Adds a logger to this group."""
        assert logger.group is None, "Logger already belongs to a group"
        logger.group = self
        self.loggers.append(logger)

    def remove_logger(self, logger):
        """Removes a logger from the group."""
        self.loggers.remove(logger)
        logger.group = None

    def process_record(self, record):
        """Like :meth:`Logger.process_record` but for all loggers in
        the group.  By default this calls into the :attr:`processor`
        function is it's not `None`.
        """
        if self.processor is not None:
            self.processor(record)

    def enable(self, force=False):
        """Convenience method to enable this group.

        :param force: Force enable loggers that were explicitly set.

        :raises AttributeError: If ``force=True`` and the disabled property of
                                a logger is read-only, typically because it was
                                overridden in a subclass.

        .. versionadded:: 1.0
        """
        self.disabled = False
        if force:
            for logger in self.loggers:
                rv = getattr(logger, "_disabled", _missing)
                if rv is not _missing:
                    logger.enable()

    def disable(self, force=False):
        """Convenience method to disable this group.

        :param force: Force disable loggers that were explicitly set.

        :raises AttributeError: If ``force=True`` and the disabled property of
                                a logger is read-only, typically because it was
                                overridden in a subclass.

        .. versionadded:: 1.0
        """
        self.disabled = True
        if force:
            for logger in self.loggers:
                rv = getattr(logger, "_disabled", _missing)
                if rv is not _missing:
                    logger.disable()


_default_dispatcher = RecordDispatcher()


def dispatch_record(record):
    """Passes a record on to the handlers on the stack.  This is useful when
    log records are created programmatically and already have all the
    information attached and should be dispatched independent of a logger.
    """
    _default_dispatcher.call_handlers(record)


# at that point we are safe to import handler
from logbook.handlers import Handler  # isort:skip

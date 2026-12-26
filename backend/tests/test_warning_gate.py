"""pytest.ini turns every warning into a failure. These prove that it does."""
import gc
import sqlite3
import threading
import warnings

import pytest
from _pytest.threadexception import collect_thread_exception
from _pytest.unraisableexception import collect_unraisable

import app.main  # noqa: F401  (runs logs.configure(), which replaces the crash hooks)


def test_a_new_warning_is_an_error():
    with pytest.raises(DeprecationWarning):
        warnings.warn("new", DeprecationWarning, stacklevel=1)


def test_an_unclosed_connection_fails_the_test(request):
    sqlite3.connect(":memory:")  # dropped without close(): the warning comes from its finalizer
    gc.collect()  # the connection and its statement cache refer to each other
    with pytest.raises(pytest.PytestUnraisableExceptionWarning):
        collect_unraisable(request.config)


def test_a_crashed_thread_fails_the_test(request):
    def crash():
        raise RuntimeError("boom")

    thread = threading.Thread(target=crash)
    thread.start()
    thread.join()
    with pytest.raises(pytest.PytestUnhandledThreadExceptionWarning):
        collect_thread_exception(request.config)

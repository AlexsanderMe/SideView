import ctypes
from weakref import ref

from sideview._backend import NativeBackend
from sideview._controller import BrowserController


class _Backend:
    uses_foreign_window = False

    def create_for_quick(self, _parent, _options, event_callback):
        self.notify = event_callback
        event_callback(NativeBackend.EVENT_READY, "")
        return 1

    def set_policy_callback(self, _handle, _callback):
        pass

    def set_capture_callback(self, _handle, callback):
        self.capture = callback

    def stop_frame_stream(self, _handle):
        pass

    def destroy(self, _handle):
        pass


def test_native_policy_dispatch_survives_handle_destruction(monkeypatch, tmp_path):
    class Library:
        def nwv_set_policy_callback(self, _handle, callback, user_data):
            self.policy = ref(callback)
            self.user_data = user_data

        def nwv_destroy(self, _handle):
            pass

        def ask(self):
            return self.policy()(self.user_data, NativeBackend.EVENT_DOWNLOAD_REQUESTED, None)

    library = Library()
    monkeypatch.setattr(NativeBackend, "_resolve_library", lambda self: tmp_path / "native-library")
    monkeypatch.setattr(NativeBackend, "_configure_signatures", lambda self: None)
    monkeypatch.setattr(ctypes, "CDLL", lambda path: library)
    backend = NativeBackend()
    handle = 7
    decisions = []

    def close_during_policy(event, _url):
        decisions.append(event)
        backend.destroy(handle)
        return False

    backend.set_policy_callback(handle, close_during_policy)
    assert library.ask() == 0
    assert decisions == [NativeBackend.EVENT_DOWNLOAD_REQUESTED]
    assert library.policy() is not None
    assert library.ask() == 0
    assert len(decisions) == 1


def test_quick_stream_delivers_latest_and_invalidates_old_callbacks(app):
    backend = _Backend()
    browser = BrowserController(backend)
    frames = []
    errors = []
    browser.frameStreamFrame.connect(frames.append)
    browser.frameStreamFailed.connect(errors.append)

    try:
        browser.create(1, quick=True)
        backend.capture(0, True, b"one", "")
        backend.capture(0, True, b"two", "")
        assert not frames
        app.processEvents()
        assert frames == [b"two"]

        previous_callback = backend.capture
        previous_callback(0, True, b"old pending", "")
        browser.detach()
        browser.create(1, quick=True)
        previous_callback(0, True, b"old late", "")
        backend.capture(0, True, b"new", "")
        app.processEvents()
        assert frames == [b"two", b"new"]

        backend.capture(0, False, b"", "ended")
        backend.capture(0, True, b"obsolete", "")
        app.processEvents()
        assert errors == ["ended"]
        assert len(frames) == 2
    finally:
        browser.dispose()


def test_document_scripts_register_once_for_each_completed_surface(app):
    class Backend(_Backend):
        def __init__(self):
            self.scripts = []

        def add_document_script(self, _handle, script):
            self.scripts.append(script)
            return True

    backend = Backend()
    browser = BrowserController(backend, document_scripts=("bridge",))
    try:
        browser.create(1, quick=True)
        abandoned = backend.notify
        browser.detach()
        browser.create(1, quick=True)
        abandoned(NativeBackend.EVENT_READY, "")
        app.processEvents()
        assert backend.scripts == ["bridge"]

        browser.detach()
        browser.create(1, quick=True)
        app.processEvents()
        assert backend.scripts == ["bridge", "bridge"]
    finally:
        browser.dispose()


def test_quick_initialization_failure_is_not_reported_as_navigation(app):
    class Backend(_Backend):
        def create_for_quick(self, _parent, _options, event_callback):
            event_callback(NativeBackend.EVENT_NAVIGATION_FAILED, "initialization")
            event_callback(NativeBackend.EVENT_INIT_FAILED, "initialization")
            return 1

    browser = BrowserController(Backend())
    initialization_errors, navigation_errors = [], []
    browser.initializationFailed.connect(initialization_errors.append)
    browser.navigationFailed.connect(navigation_errors.append)
    try:
        browser.create(1, quick=True)
        app.processEvents()
        assert initialization_errors == ["initialization"]
        assert not navigation_errors
    finally:
        browser.dispose()

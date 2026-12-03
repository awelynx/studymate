"""Process and permission checks used only when the Agent starts perception."""

import atexit
from contextlib import closing, suppress
import ctypes
from ctypes.util import find_library
from functools import cache
import os
import select
import signal
import subprocess
import sys
from threading import Event, Thread


PARENT_ENV = "STUDYMATE_PERCEPTION_PARENT_PID"
CAMERA_DENIED = 42


def is_managed():
    return PARENT_ENV in os.environ


def watch_parent(parent_pid):
    if os.getppid() != parent_pid:
        os._exit(1)
    if sys.platform == "darwin":
        # Watch outside the capture process so native code cannot delay parent-death handling.
        watcher = subprocess.Popen(
            [sys.executable, "-m", "perception.managed", str(parent_pid), str(os.getpid())],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        )
        with watcher.stdout:
            ready = watcher.stdout.read(1) == b"1"
        if ready:
            def reap_watcher():
                with suppress(ProcessLookupError):
                    watcher.terminate()
                watcher.wait()

            atexit.register(reap_watcher)
            if os.getppid() != parent_pid:
                os._exit(1)
            return
        watcher.wait()
        raise SystemExit("Could not monitor the Agent parent.")

    def monitor():
        pause = Event()
        while os.getppid() == parent_pid:
            pause.wait(1)
        # Do not wait for a camera read or third-party cleanup after the Agent dies.
        os._exit(1)

    if os.getppid() != parent_pid:
        os._exit(1)
    Thread(target=monitor, daemon=True, name="study-mate-parent-watch").start()


def watch_macos(parent_pid, child_pid):
    with closing(select.kqueue()) as queue:
        events = [
            select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD, fflags=select.KQ_NOTE_EXIT)
            for pid in (parent_pid, child_pid)
        ]
        try:
            queue.control(events, 0)
        except ProcessLookupError:
            parent_exited = True
        else:
            sys.stdout.buffer.write(b"1")
            sys.stdout.buffer.flush()
            parent_exited = queue.control(None, 1)[0].ident == parent_pid
        if parent_exited and os.getppid() == child_pid:
            with suppress(ProcessLookupError):
                os.kill(child_pid, signal.SIGKILL)


def prepare_child():
    if not is_managed():
        return
    watch_parent(int(os.environ[PARENT_ENV]))

    def stop(_signum, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)


@cache
def _camera_authorization():
    av = ctypes.CDLL(find_library("AVFoundation"))
    objc = ctypes.CDLL(find_library("objc"))
    pointer = ctypes.c_void_p
    objc.objc_getClass.argtypes = objc.sel_registerName.argtypes = [ctypes.c_char_p]
    objc.objc_getClass.restype = objc.sel_registerName.restype = pointer
    device = objc.objc_getClass(b"AVCaptureDevice")
    selector = objc.sel_registerName(b"authorizationStatusForMediaType:")
    video = pointer.in_dll(av, "AVMediaTypeVideo")
    send = ctypes.CFUNCTYPE(ctypes.c_long, pointer, pointer, pointer)(("objc_msgSend", objc))
    return lambda: send(device, selector, video)


def check_camera_permission():
    if not is_managed() or sys.platform != "darwin":
        return
    try:
        authorization = _camera_authorization()()
    except (AttributeError, OSError, ValueError):
        return
    # AVAuthorizationStatusRestricted / AVAuthorizationStatusDenied.
    if authorization in (1, 2):
        raise SystemExit(CAMERA_DENIED)


if __name__ == "__main__":
    watch_macos(*(int(pid) for pid in sys.argv[1:]))

"""Atomically publish a completed sibling directory without replacing another writer."""

import ctypes
import errno
import os
import sys
import time
from pathlib import Path

from .LoggingConfig import get_logger

logger = get_logger(__name__)

# Six waits total five seconds. A delayed caller also stops at the elapsed limit.
_RETRY_DELAYS = (0.1, 0.2, 0.4, 0.8, 1.5, 2.0)
_MAX_ELAPSED = 6.0


def _rename_new_directory(stage: Path, destination: Path) -> None:
    if os.name == "nt":
        # Windows rename refuses an existing destination, including an empty directory.
        stage.rename(destination)
        return

    # A plain POSIX rename can replace a concurrently created empty directory.
    # Use the platform's exclusive rename or fail without publishing.
    libc = ctypes.CDLL(None, use_errno=True)
    source, target = os.fsencode(stage.absolute()), os.fsencode(destination.absolute())
    if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        rename = libc.renameat2
        rename.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        # AT_FDCWD is ignored for absolute paths. RENAME_NOREPLACE is 1.
        result = rename(-100, source, -100, target, 1)
    elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        result = rename(source, target, 0x00000004)  # RENAME_EXCL
    else:
        raise OSError(
            errno.ENOTSUP,
            "Atomic no-overwrite directory publication unavailable",
            destination,
        )
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), stage, None, destination)


def publish_directory(stage: Path, destination: Path) -> None:
    """Promote this verified tree once, tolerating a short Windows file lock."""
    started = time.monotonic()
    for attempt in range(1, len(_RETRY_DELAYS) + 2):
        try:
            _rename_new_directory(stage, destination)
            return
        except OSError as error:
            # winerror is supplied by the Windows OS. POSIX permission errors
            # and cross-device renames must propagate immediately.
            code = getattr(error, "winerror", None)
            if code not in (5, 32, 33):
                raise
            if os.path.lexists(destination):
                raise FileExistsError(
                    errno.EEXIST, "Publication destination exists", destination
                ) from error
            if attempt <= len(_RETRY_DELAYS):
                delay = _RETRY_DELAYS[attempt - 1]
                if time.monotonic() - started + delay <= _MAX_ELAPSED:
                    logger.warning(
                        "Directory publication at %s blocked by Windows error %s on attempt %s",
                        destination,
                        code,
                        attempt,
                    )
                    time.sleep(delay)
                    if time.monotonic() - started <= _MAX_ELAPSED:
                        continue
            # Preserve the exception type, OS error number and original paths
            # in the worker's existing error contract, including on Python 3.10.
            error.strerror = (
                f"{error.strerror} (directory publication failed after {attempt} "
                f"attempts in {time.monotonic() - started:.2f}s, Windows error {code})"
            )
            raise

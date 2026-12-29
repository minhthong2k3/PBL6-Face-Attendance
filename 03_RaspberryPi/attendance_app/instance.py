"""Process locks for Windows and Linux; lock files must never be deleted."""
import os
from pathlib import Path
import stat


_LOCK_PLATFORM = os.name


def _reject_link_path(path):
    """Reject symlinks and Windows junctions before using a lock pathname."""
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise RuntimeError("Lock paths must not contain symlinks or junctions.")


def _open_lock_file(path):
    path = Path(path).absolute()
    _reject_link_path(path)
    if _LOCK_PLATFORM == "posix":
        parent_info = path.parent.stat()
        if (not stat.S_ISDIR(parent_info.st_mode) or parent_info.st_uid != os.getuid()
                or stat.S_IMODE(parent_info.st_mode) & 0o077):
            raise RuntimeError("The lock directory must be private (0700) and owned by the service user.")
        # The private parent directory protects against another local account
        # swapping parents. O_NOFOLLOW also closes the leaf symlink race.
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
        descriptor = os.open(path, flags, 0o600)
        try:
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077):
                raise RuntimeError("The lock must be a private regular file owned by the service user.")
            handle = os.fdopen(descriptor, "a+b")
        except BaseException:
            os.close(descriptor)
            raise
    elif _LOCK_PLATFORM == "nt":
        handle = path.open("a+b")
    else:
        raise RuntimeError("Only Windows and Linux process locks are supported.")
    try:
        if handle.seek(0, 2) == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        return handle
    except BaseException:
        handle.close()
        raise


def _lock(handle, *, release=False):
    if _LOCK_PLATFORM == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK if release else msvcrt.LK_NBLCK, 1)
    elif _LOCK_PLATFORM == "posix":
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN if release else fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        raise RuntimeError("Only Windows and Linux process locks are supported.")


def _release_handle(handle):
    try:
        _lock(handle, release=True)
    finally:
        handle.close()


class RuntimeOwner:
    def __init__(self, runtime):
        self.path = Path(runtime) / "server.lock"
        self.handle = None

    def __enter__(self):
        if self.handle is not None:
            raise RuntimeError("Runtime owner is already acquired.")
        handle = _open_lock_file(self.path)
        try:
            _lock(handle)
        except OSError:
            handle.close()
            raise RuntimeError("Runtime is in use. Stop the existing web service first; do not delete the lock file.") from None
        except BaseException:
            handle.close()
            raise
        self.handle = handle
        return self

    def __exit__(self, *exc):
        handle, self.handle = self.handle, None
        if handle is not None:
            _release_handle(handle)

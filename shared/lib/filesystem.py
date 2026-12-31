"""Native filesystem paths for Python I/O (never for URLs or shell arguments)."""
from __future__ import annotations
import ntpath
import os
from pathlib import Path


def io_path(path: os.PathLike | str) -> Path:
    """Allow Windows file I/O beyond MAX_PATH without changing machine policy.

    Runtime state may be nested below a user-selected data directory. The extended
    absolute syntax works whether or not LongPathsEnabled is set by an admin.
    Keep normal paths everywhere else, particularly Git and browser references.
    """
    value = os.fspath(path)
    if os.name != "nt" or value.startswith("\\\\?\\"):
        return Path(value)
    value = os.path.abspath(value)
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + value)

_WINDOWS = os.name == "nt"


def _windows_fd_path(fd: int) -> str:
    """Query the opened handle, not its potentially replaced input pathname."""
    import ctypes
    from ctypes import wintypes
    from msvcrt import get_osfhandle

    # https://learn.microsoft.com/windows/win32/api/fileapi/
    # nf-fileapi-getfinalpathnamebyhandlew (normalized DOS/UNC path, flags=0).
    query = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    query.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    query.restype = wintypes.DWORD
    handle = get_osfhandle(fd)
    size = 512
    while True:
        buffer = ctypes.create_unicode_buffer(size)
        length = query(handle, buffer, size, 0)
        if not length:
            raise ctypes.WinError(ctypes.get_last_error())
        if length < size:
            return buffer.value
        size = length + 1


def _without_extended_prefix(path: str) -> str:
    if path.startswith("\\\\?\\UNC\\"):
        path = "\\\\" + path[8:]
    elif path.startswith("\\\\?\\"):
        path = path[4:]
    return path


def resolved_path(path: Path) -> str:
    """Resolve with native I/O, retaining the ordinary spelling for stable references."""
    resolved = str(path.resolve())
    return _without_extended_prefix(resolved) if _WINDOWS else resolved


def _windows_path_key(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(_without_extended_prefix(path)))


def open_regular_input(path: Path) -> int:
    """No bytes are read until this exact descriptor is verified."""
    if _WINDOWS:
        fd = os.open(path, os.O_RDONLY | os.O_BINARY)
        try:
            if _windows_path_key(_windows_fd_path(fd)) != _windows_path_key(str(path)):
                raise ValueError("dependency opened handle escaped its validated path")
            return fd
        except BaseException:
            os.close(fd)
            raise
    # Walk from a stable filesystem root. O_NOFOLLOW on *every* component
    # closes parent-directory symlink/ABA windows, not only leaf substitution.
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.anchor, directory_flags)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, directory_flags, dir_fd=parent)
            os.close(parent)
            parent = child
        return os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    finally:
        os.close(parent)

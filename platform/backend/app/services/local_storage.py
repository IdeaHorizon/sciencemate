"""Drive letters only. Never expose the application data path in inventory."""

import shutil
import sys
from pathlib import PureWindowsPath

import psutil

from app.config import DataRootError, data_root


def windows_drives() -> list[dict]:
    if sys.platform != "win32":
        return []
    try:
        application = data_root("state").drive.upper()
    except DataRootError:
        application = ""
    try:
        partitions = psutil.disk_partitions(all=False)
    except OSError:
        partitions = []
    letters = {
        PureWindowsPath(p.mountpoint).drive.upper()
        for p in partitions
        if "fixed" in p.opts.split(",")
    }
    # A portable installation may itself live on removable storage.
    if application:
        letters.add(application)
    drives = []
    for drive in sorted(letters):
        if len(drive) != 2 or drive[1] != ":":
            continue
        try:
            free = shutil.disk_usage(drive + "\\").free
        except OSError:
            free = None
        drives.append({"drive": drive, "free_bytes": free, "app_data": drive == application})
    return drives

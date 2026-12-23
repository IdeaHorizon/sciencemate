from pathlib import PureWindowsPath
from types import SimpleNamespace

from app.services import local_storage


def test_drive_inventory_distinguishes_app_data_from_project_space(monkeypatch):
    monkeypatch.setattr(local_storage, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(local_storage, "data_root", lambda _: PureWindowsPath("c:/private/state"))
    partitions = [
        SimpleNamespace(opts="rw,fixed", mountpoint=drive + ":\\") for drive in "CDE"
    ] + [SimpleNamespace(opts="rw,remote", mountpoint="Z:\\")]
    monkeypatch.setattr(local_storage.psutil, "disk_partitions", lambda all: partitions)

    def usage(path):
        if path == "E:\\":
            raise OSError("drive unavailable")
        return SimpleNamespace(free={"C:\\": 17, "D:\\": 128}[path])

    monkeypatch.setattr(local_storage.shutil, "disk_usage", usage)
    assert local_storage.windows_drives() == [
        {"drive": "C:", "free_bytes": 17, "app_data": True},
        {"drive": "D:", "free_bytes": 128, "app_data": False},
        {"drive": "E:", "free_bytes": None, "app_data": False},
    ]

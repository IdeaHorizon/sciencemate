import assert from "node:assert/strict";
import test from "node:test";
import { formatCapacity, projectDrive } from "./storage.ts";

test("a change of Windows project root selects only the corresponding drive", () => {
  const drives = [
    { drive: "C:", free_bytes: 17 * 1024 ** 3, app_data: true },
    { drive: "D:", free_bytes: 128 * 1024 ** 3, app_data: false },
  ];
  assert.equal(projectDrive("C:\\Users\\中文 目录", drives), drives[0]);
  assert.equal(projectDrive("d:/new folder", drives), drives[1]);
  assert.equal(formatCapacity(drives[1].free_bytes), "128 GB");
  for (const invalid of ["", "D:relative", "/data", "E:/other", "//server/share"]) {
    assert.equal(projectDrive(invalid, drives), undefined);
  }
  assert.equal(projectDrive("D:/data"), undefined);
  assert.equal(formatCapacity(null), "—");
});

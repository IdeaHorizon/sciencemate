"""Authenticode coverage for every native binary shipped in the Windows app.

No trust stores or security settings are changed. A release needs signatures
that Windows validates; an attached certificate alone is not sufficient.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile


DEFAULT_TIMESTAMP_URL = "http://timestamp.digicert.com"
SIGNATURE_MANIFEST = "windows-signatures.json"
NATIVE_SUFFIXES = {".exe", ".dll", ".pyd", ".node", ".ocx", ".cpl", ".scr"}


class SigningCertificate:
    def __init__(self, *, pfx=None, thumbprint: str = "", password: str = "",
                 timestamp: str = DEFAULT_TIMESTAMP_URL):
        self.pfx = pfx
        self.thumbprint = thumbprint
        self.expected_thumbprint = thumbprint
        self.password = password
        self.timestamp = timestamp

    def describe(self) -> str:
        return f"CurrentUser\\My 里的 {self.thumbprint}" if self.thumbprint else str(self.pfx)

    def env(self) -> dict[str, str]:
        return {"AFS_SIGN_PFX": str(self.pfx or ""),
                "AFS_SIGN_PASSWORD": self.password,
                "AFS_SIGN_THUMBPRINT": self.thumbprint,
                "AFS_SIGN_TIMESTAMP": self.timestamp}


def the_signing_certificate(pfx: str, thumbprint: str) -> SigningCertificate | None:
    pfx = (pfx or os.environ.get("WINDOWS_SIGNING_PFX") or "").strip()
    thumbprint = (thumbprint or os.environ.get("WINDOWS_SIGNING_THUMBPRINT") or "").strip()
    stamp = os.environ.get("WINDOWS_SIGNING_TIMESTAMP") or DEFAULT_TIMESTAMP_URL
    if thumbprint:
        return SigningCertificate(thumbprint=thumbprint, timestamp=stamp)
    if not pfx:
        return None
    path = Path(pfx).expanduser().resolve()
    if not path.is_file():
        raise SystemExit(f"签名证书不在：{path}")
    return SigningCertificate(pfx=path, password=os.environ.get("WINDOWS_SIGNING_PASSWORD", ""),
                              timestamp=stamp)


_RECORD_SCRIPT = r"""
    $signature = Get-AuthenticodeSignature -LiteralPath $target -ErrorAction Stop
    $thumb = if ($signature.SignerCertificate) { $signature.SignerCertificate.Thumbprint } else { '' }
    $records.Add(@{path=$target; status=$signature.Status.ToString(); thumbprint=$thumb;
                   stamped=[bool]$signature.TimeStamperCertificate})
"""
_SCRIPT_HEADER = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$targets = ConvertFrom-Json ([IO.File]::ReadAllText($env:AFS_SIGN_INPUT))
$records = New-Object 'System.Collections.Generic.List[object]'
"""
_READ_SCRIPT = _SCRIPT_HEADER + "foreach ($target in $targets) {\n" + _RECORD_SCRIPT + r"""
}
ConvertTo-Json -InputObject @($records.ToArray()) -Compress -Depth 4
"""
_SIGN_SCRIPT = _SCRIPT_HEADER + r"""
if ($env:AFS_SIGN_THUMBPRINT) {
    $cert = Get-Item ('Cert:\CurrentUser\My\' + $env:AFS_SIGN_THUMBPRINT)
} else {
    $cert = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2(
        $env:AFS_SIGN_PFX, $env:AFS_SIGN_PASSWORD)
}
foreach ($target in $targets) {
    $null = Set-AuthenticodeSignature -LiteralPath $target -Certificate $cert `
        -HashAlgorithm SHA256 -TimestampServer $env:AFS_SIGN_TIMESTAMP -ErrorAction Stop
""" + _RECORD_SCRIPT + r"""
    if ($signature.Status.ToString() -ne 'Valid' -or
        $thumb -ne $cert.Thumbprint -or -not $signature.TimeStamperCertificate) {
        throw ("Signature verification failed: " + $target + " (" +
               $signature.Status.ToString() + "): " + $signature.StatusMessage)
    }
}
ConvertTo-Json -InputObject @($records.ToArray()) -Compress -Depth 4
"""


def _run_signatures(targets: list[Path], certificate: SigningCertificate | None = None) -> dict:
    """One PowerShell process per batch; neither passwords nor paths are shell code."""
    if not targets:
        return {}
    if len(targets) > 128:
        result = {}
        for offset in range(0, len(targets), 128):
            batch = targets[offset:offset + 128]
            result.update(_run_signatures(batch, certificate))
            print(f"  {'签名' if certificate is not None else '验签'}进度："
                  f"{offset + len(batch)}/{len(targets)}")
        return result
    names = [str(path) for path in targets]
    with tempfile.TemporaryDirectory(prefix="sciencemate-signatures-") as folder:
        manifest = Path(folder) / "targets.json"
        manifest.write_text(json.dumps(names, ensure_ascii=False), encoding="utf-8")
        env = {**os.environ, "AFS_SIGN_INPUT": str(manifest)}
        if certificate is not None:
            env.update(certificate.env())
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             _SIGN_SCRIPT if certificate is not None else _READ_SCRIPT],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=max(300, 300 * len(targets)) if certificate is not None else 600)
    if proc.returncode:
        raise SystemExit(f"Windows 签名检查失败：{(proc.stderr or proc.stdout or '').strip()[:1600]}")
    try:
        records = json.loads(proc.stdout.lstrip("\ufeff"))
        if not isinstance(records, list) or len(records) != len(names):
            raise ValueError("signature result count differs from input")
        result = {}
        for record in records:
            if (not isinstance(record, dict) or record.get("path") not in names
                    or not isinstance(record.get("status"), str)
                    or not isinstance(record.get("thumbprint"), str)
                    or not isinstance(record.get("stamped"), bool)
                    or record["path"] in result):
                raise ValueError("invalid signature result")
            result[record["path"]] = record
        if set(result) != set(names):
            raise ValueError("missing signature result")
        return result
    except (ValueError, TypeError) as exc:
        raise SystemExit(f"Windows 返回了不完整的签名检查结果：{exc}") from exc


def _require_valid(path: Path, signature: dict, *, timestamp: bool = False,
                   thumbprint: str = "") -> None:
    if signature["status"] != "Valid" or not signature["thumbprint"]:
        raise SystemExit(f"{path} 的签名不受信任或已损坏（{signature['status']}），停止出包")
    if thumbprint and signature["thumbprint"].upper() != thumbprint.upper():
        raise SystemExit(f"{path} 的签名者不是本次指定的证书，停止出包")
    if timestamp and not signature["stamped"]:
        raise SystemExit(f"{path} 的签名缺少时间戳，停止出包")


def sign_the_binary(target: Path, certificate: SigningCertificate) -> None:
    signature = _run_signatures([target], certificate)[str(target)]
    _require_valid(target, signature, timestamp=True, thumbprint=certificate.expected_thumbprint)
    certificate.expected_thumbprint = signature["thumbprint"]


def preflight_certificate(certificate: SigningCertificate) -> None:
    """Fail before building if the key, trust chain or timestamp service is unusable."""
    with tempfile.TemporaryDirectory(prefix="sciencemate-certificate-check-") as folder:
        probe = Path(folder) / "probe.ps1"
        probe.write_text("# ScienceMate signing preflight\n", encoding="utf-8")
        sign_the_binary(probe, certificate)


def package_binaries(root: Path) -> dict[str, Path]:
    """Detect PE content, including extensionless helpers and Python .pyd files.

    The caller supplies an extended-length I/O path on Windows, as used by the
    packager's ZIP writer. Errors must propagate rather than silently omit files.
    """
    found = {}

    def onerror(error):
        raise error

    for directory, _, files in os.walk(root, onerror=onerror, followlinks=False):
        for name in files:
            path = Path(directory) / name
            with path.open("rb") as handle:
                header = handle.read(64)
                pe = False
                if header[:2] == b"MZ" and len(header) == 64:
                    handle.seek(struct.unpack_from("<I", header, 60)[0])
                    pe = handle.read(4) == b"PE\0\0"
            if pe:
                found[path.relative_to(root).as_posix()] = path
            elif path.suffix.lower() in NATIVE_SUFFIXES:
                raise SystemExit(f"包内原生文件不是有效的 PE：{path}")
    if not found:
        raise SystemExit(f"{root} 里没有可验签的 Windows 二进制文件")
    return dict(sorted(found.items()))


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def sign_package(root: Path, certificate: SigningCertificate) -> None:
    binaries = package_binaries(root)
    signatures = _run_signatures(list(binaries.values()))
    unsigned = []
    for path in binaries.values():
        signature = signatures[str(path)]
        if signature["status"] == "NotSigned" and not signature["thumbprint"]:
            unsigned.append(path)
        else:
            # Preserve upstream signatures. Never overwrite a broken/untrusted signature.
            _require_valid(path, signature)
    signatures.update(_run_signatures(unsigned, certificate))
    unsigned_names = {str(path) for path in unsigned}
    records = {}
    for name, path in binaries.items():
        signature = signatures[str(path)]
        added = str(path) in unsigned_names
        _require_valid(path, signature, timestamp=added,
                       thumbprint=certificate.expected_thumbprint if added else "")
        records[name] = {"sha256": _sha256(path), "thumbprint": signature["thumbprint"],
                         "stamped": signature["stamped"], "signed_by_build": added}
    (root / SIGNATURE_MANIFEST).write_text(
        json.dumps({"schema": 1, "files": records}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    print(f"  Windows 签名：补签 {len(unsigned)}，保留上游有效签名 {len(binaries) - len(unsigned)}")
    verify_package(root)


def verify_package(root: Path) -> None:
    binaries = package_binaries(root)
    try:
        manifest = json.loads((root / SIGNATURE_MANIFEST).read_text(encoding="utf-8"))
        if manifest["schema"] != 1 or set(manifest["files"]) != set(binaries):
            raise ValueError("binary inventory changed")
        records = manifest["files"]
        for name, path in binaries.items():
            record = records[name]
            if (not isinstance(record["thumbprint"], str) or not record["thumbprint"]
                    or not isinstance(record["stamped"], bool)
                    or not isinstance(record["signed_by_build"], bool)):
                raise ValueError(f"invalid signature record: {name}")
            if _sha256(path) != record["sha256"]:
                raise ValueError(f"binary changed after signing: {name}")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SystemExit(f"Windows 签名清单与包内文件不一致：{exc}") from exc
    signatures = _run_signatures(list(binaries.values()))
    for name, path in binaries.items():
        record = records[name]
        _require_valid(path, signatures[str(path)],
                       timestamp=record["signed_by_build"] or record["stamped"],
                       thumbprint=record["thumbprint"])
    print(f"  已验证全部 {len(binaries)} 个 Windows 二进制文件（签名、签名者、SHA-256）")


def verify_installer(setup: Path, certificate: SigningCertificate) -> None:
    signature = _run_signatures([setup])[str(setup)]
    _require_valid(setup, signature, timestamp=True, thumbprint=certificate.expected_thumbprint)

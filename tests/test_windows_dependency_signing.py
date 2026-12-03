"""A signed installer must not hide unsigned or changed native dependencies."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import struct
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts/package" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def signing():
    return load("windows_signing")


def pe(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    header = bytearray(64)
    header[:2] = b"MZ"
    struct.pack_into("<I", header, 60, 64)
    path.write_bytes(header + b"PE\0\0" + b"fixture")
    return path


def signature(path, status="Valid", thumbprint="UPSTREAM", stamped=True):
    return {"path": str(path), "status": status, "thumbprint": thumbprint, "stamped": stamped}


def simulate_windows(signing, monkeypatch, states):
    signed = []

    def operation(paths, certificate=None):
        result = {}
        for path in paths:
            if certificate is not None:
                signed.append(path)
                with path.open("ab") as output:
                    output.write(b"simulated Authenticode certificate table")
                states[str(path)] = signature(path, thumbprint="OURS")
            result[str(path)] = states.get(str(path), signature(path, "NotSigned", "", False))
        return result

    monkeypatch.setattr(signing, "_run_signatures", operation)
    return signed


def test_finds_python_extensions_and_helpers_by_content(signing, tmp_path):
    if sys.platform == "win32":
        tmp_path = Path("\\\\?\\" + str(tmp_path))
    names = ["ScienceMate.exe", "webview.DLL", "Resources/python/Lib/site-packages/sqlalchemy/"
             "util/_collections_cy.cp312-win_amd64.pyd", "Resources/git/libexec/helper",
             "Resources/addon.node", "/".join(["long-directory" * 3] * 7) + "/native.pyd"]
    for name in names:
        pe(tmp_path / name)
    (tmp_path / "data.txt").write_text("not native code")
    assert set(signing.package_binaries(tmp_path)) == set(names)


def test_corrupt_native_file_is_not_silently_omitted(signing, tmp_path):
    (tmp_path / "broken.pyd").write_bytes(b"truncated native extension")
    with pytest.raises(SystemExit, match="PE"):
        signing.package_binaries(tmp_path)


def test_signs_internal_dependencies_and_keeps_upstream_signature(signing, tmp_path, monkeypatch):
    upstream = pe(tmp_path / "Microsoft.WebView2.dll")
    extension = pe(tmp_path / "Resources/python/sqlalchemy/_collections_cy.pyd")
    helper = pe(tmp_path / "Resources/git/helper")
    original = upstream.read_bytes()
    states = {str(upstream): signature(upstream, stamped=False)}
    signed = simulate_windows(signing, monkeypatch, states)
    signing.sign_package(tmp_path, signing.SigningCertificate(thumbprint="OURS"))
    assert set(signed) == {extension, helper}
    assert upstream.read_bytes() == original
    records = json.loads((tmp_path / signing.SIGNATURE_MANIFEST).read_text(encoding="utf-8"))["files"]
    for name, record in records.items():
        assert record["sha256"] == hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
    assert records["Microsoft.WebView2.dll"]["thumbprint"] == "UPSTREAM"
    assert records["Resources/python/sqlalchemy/_collections_cy.pyd"]["signed_by_build"] is True


@pytest.mark.parametrize("status", ["HashMismatch", "NotTrusted", "UnknownError", "NotSupportedFileFormat"])
def test_invalid_existing_signature_stops_build_without_overwriting(signing, tmp_path, monkeypatch, status):
    path = pe(tmp_path / "dependency.pyd")
    signed = simulate_windows(signing, monkeypatch, {str(path): signature(path, status)})
    with pytest.raises(SystemExit, match=status):
        signing.sign_package(tmp_path, signing.SigningCertificate(thumbprint="OURS"))
    assert signed == []
    assert not (tmp_path / signing.SIGNATURE_MANIFEST).exists()


@pytest.mark.parametrize("change", ["changed", "added", "missing", "untrusted"])
def test_installed_package_is_rechecked_against_signed_inventory(signing, tmp_path, monkeypatch, change):
    extension = pe(tmp_path / "sqlalchemy.pyd")
    states = {}
    simulate_windows(signing, monkeypatch, states)
    signing.sign_package(tmp_path, signing.SigningCertificate(thumbprint="OURS"))
    if change == "changed":
        with extension.open("ab") as output:
            output.write(b"tampered after signing")
    elif change == "added":
        pe(tmp_path / "missed.dll")
    elif change == "missing":
        extension.unlink()
        pe(tmp_path / "replacement.dll")
    else:
        states[str(extension)] = signature(extension, "NotTrusted", "OURS")
    with pytest.raises(SystemExit):
        signing.verify_package(tmp_path)


@pytest.mark.parametrize("status,thumb,stamp", [
    ("HashMismatch", "OURS", True), ("UnknownError", "OURS", True),
    ("Valid", "OTHER", True), ("Valid", "OURS", False),
])
def test_signing_requires_trust_expected_publisher_and_timestamp(signing, tmp_path, monkeypatch,
                                                               status, thumb, stamp):
    target = pe(tmp_path / "dependency.pyd")
    monkeypatch.setattr(signing, "_run_signatures", lambda *args:
                        {str(target): signature(target, status, thumb, stamp)})
    with pytest.raises(SystemExit):
        signing.sign_the_binary(target, signing.SigningCertificate(thumbprint="OURS"))


def test_pfx_signer_is_pinned_for_later_verification(signing, tmp_path, monkeypatch):
    target = pe(tmp_path / "setup.exe")
    monkeypatch.setattr(signing, "_run_signatures", lambda *args:
                        {str(target): signature(target, thumbprint="FROM_PFX")})
    certificate = signing.SigningCertificate(pfx=tmp_path / "certificate.pfx")
    signing.sign_the_binary(target, certificate)
    assert certificate.expected_thumbprint == "FROM_PFX"
    assert certificate.env()["AFS_SIGN_THUMBPRINT"] == ""  # PFX is not necessarily in the store.
    monkeypatch.setattr(signing, "_run_signatures", lambda *args:
                        {str(target): signature(target, thumbprint="DIFFERENT")})
    with pytest.raises(SystemExit):
        signing.verify_installer(target, certificate)


@pytest.mark.parametrize("malformed", [[], [{"path": "wrong"}], None, "not json"])
def test_incomplete_powershell_results_are_fatal(signing, tmp_path, monkeypatch, malformed):
    target = pe(tmp_path / "dependency.pyd")
    monkeypatch.setattr(signing.subprocess, "run", lambda *args, **kwargs:
                        subprocess.CompletedProcess(args, 0, json.dumps(malformed), ""))
    with pytest.raises(SystemExit, match="签名检查结果"):
        signing._run_signatures([target])


def test_paths_and_password_are_data_not_powershell_source(signing, tmp_path, monkeypatch):
    target = pe(tmp_path / "研究 [1] $not_code ' quote.pyd")
    password = "private-password-$not_code"

    def run(command, **kwargs):
        assert password not in " ".join(command)
        assert str(target) not in command[-1]
        assert kwargs["env"]["AFS_SIGN_PASSWORD"] == password
        assert json.loads(Path(kwargs["env"]["AFS_SIGN_INPUT"]).read_text(encoding="utf-8")) == [str(target)]
        return subprocess.CompletedProcess(command, 0,
                                           json.dumps([signature(target, thumbprint="OURS")]), "")

    monkeypatch.setattr(signing.subprocess, "run", run)
    signing.sign_the_binary(target, signing.SigningCertificate(thumbprint="OURS", password=password))


def test_release_refuses_missing_certificate_before_building(monkeypatch):
    builder = load("build_windows_app")
    monkeypatch.setattr(builder.sys, "platform", "win32")
    monkeypatch.setattr(builder.payload_release, "the_personal_edition_is_built_from_the_public_tree",
                        lambda *args: None)
    monkeypatch.setattr(builder, "the_signing_certificate", lambda *args: None)
    monkeypatch.setattr(builder, "find_uv", lambda: pytest.fail("must fail before building"))
    with pytest.raises(SystemExit, match="--allow-unsigned"):
        builder.main(["--installer", "--skip-check"])


@pytest.mark.parametrize(("flags", "certificate_present", "accepted"), [
    (["--edition", "personal", "--unsigned-personal-release"], False, True),
    (["--edition", "pro", "--unsigned-personal-release"], False, False),
    (["--unsigned-personal-release", "--skip-check"], False, False),
    (["--unsigned-personal-release", "--allow-unsigned"], False, False),
    (["--unsigned-personal-release"], True, False),
])
def test_personal_unsigned_release_is_explicit_and_scoped(monkeypatch, flags, certificate_present, accepted):
    builder = load("build_windows_app")
    monkeypatch.setattr(builder.sys, "platform", "win32")
    monkeypatch.setattr(builder.payload_release, "the_personal_edition_is_built_from_the_public_tree",
                        lambda *args: None)
    monkeypatch.setattr(builder, "the_signing_certificate",
                        lambda *args: builder.SigningCertificate(thumbprint="test") if certificate_present else None)

    def begin_build():
        raise RuntimeError("toolchain started")

    monkeypatch.setattr(builder, "find_uv", begin_build)
    if accepted:
        with pytest.raises(RuntimeError, match="toolchain started"):
            builder.main(flags)
    else:
        with pytest.raises(SystemExit):
            builder.main(flags)


def test_skip_check_does_not_skip_signed_installer_verification(tmp_path, monkeypatch):
    builder = load("build_windows_app")
    monkeypatch.setattr(builder.sys, "platform", "win32")
    monkeypatch.setattr(builder, "DIST", tmp_path)
    certificate = builder.SigningCertificate(thumbprint="OURS")
    monkeypatch.setattr(builder, "the_signing_certificate", lambda *args: certificate)
    monkeypatch.setattr(builder, "find_uv", lambda: "uv")
    for name in ("build_the_ssh_password_helper", "stage_into_the_package", "unstage_from_the_package", "build_the_wheel",
                 "place_the_tectonic", "place_the_biber", "place_the_git", "place_the_webview2_sdk",
                 "build_the_shell", "build_the_uninstaller", "write_the_backend_json",
                 "export_the_shell_for_the_payload"):
        monkeypatch.setattr(builder, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(builder, "install_the_runtime", lambda *args: tmp_path / "python.exe")
    for name in ("the_personal_edition_is_built_from_the_public_tree", "stage_the_pro_only_things",
                 "write_the_edition"):
        monkeypatch.setattr(builder.payload_release, name, lambda *args: None)
    calls = []
    monkeypatch.setattr(builder.windows_signing, "preflight_certificate", lambda *args: calls.append("preflight"))
    monkeypatch.setattr(builder.windows_signing, "sign_package", lambda *args: calls.append("sign"))
    monkeypatch.setattr(builder.windows_signing, "verify_package", lambda *args: calls.append("verify"))
    monkeypatch.setattr(builder, "make_the_installer", lambda *args: tmp_path / "Setup.exe")
    monkeypatch.setattr(builder, "prove_the_package_works", lambda *args, **kwargs: pytest.fail("functional check"))
    monkeypatch.setattr(builder, "prove_the_installer_works", lambda *args: pytest.fail("functional check"))
    monkeypatch.setattr(builder, "prove_the_signature_survived_the_payload",
                        lambda setup, cert: calls.append((setup, cert)))
    assert builder.main(["--installer", "--skip-check"]) == 0
    assert calls == ["preflight", "sign", "verify", (tmp_path / "Setup.exe", certificate)]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Authenticode SIP")
def test_native_pyd_signatures_are_read_and_untrusted_ones_are_rejected(signing, tmp_path):
    """Exercise the real SIP on a .pyd without changing the machine's trust stores."""
    source = tmp_path / "Dependency.cs"
    source.write_text("public class Dependency {}")
    target = tmp_path / "研究 [1] $quote ' _collections_cy.pyd"
    compiler = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
    subprocess.run([compiler, "/nologo", "/target:library", f"/out:{target}", str(source)], check=True)
    script = tmp_path / "sign.ps1"
    script.write_text(r'''param([string]$Target)
$ErrorActionPreference = 'Stop'
$certificate = New-SelfSignedCertificate -Type CodeSigningCert -Subject 'CN=ScienceMate isolated dependency test' -CertStoreLocation Cert:\CurrentUser\My -NotAfter (Get-Date).AddDays(1)
try {
    $signature = Set-AuthenticodeSignature -LiteralPath $Target -Certificate $certificate -HashAlgorithm SHA256
    if (-not $signature.SignerCertificate) { throw 'No signature was written' }
} finally {
    Remove-Item ('Cert:\CurrentUser\My\' + $certificate.Thumbprint) -DeleteKey
}
''', encoding="utf-8")
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(script), str(target)],
                   capture_output=True, check=True, timeout=60)
    record = signing._run_signatures([target])[str(target)]
    assert record["thumbprint"]
    assert record["status"] != "Valid"
    with pytest.raises(SystemExit):
        signing.sign_package(tmp_path, signing.SigningCertificate(thumbprint="unused"))

    # Real PowerShell must also handle the extended-length paths used by ZIP assembly.
    long_target = Path("\\\\?\\" + str(tmp_path)).joinpath(*(["long-directory" * 3] * 7), "native.pyd")
    long_target.parent.mkdir(parents=True)
    long_target.write_bytes(target.read_bytes())
    long_record = signing._run_signatures([target, long_target])[str(long_target)]
    assert long_record["thumbprint"] == record["thumbprint"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows signing script parser")
def test_native_signing_script_parses(signing, tmp_path):
    source = tmp_path / "signing-source.ps1"
    source.write_text(signing._SIGN_SCRIPT, encoding="utf-8")
    parser = tmp_path / "parse.ps1"
    parser.write_text(r'''param([string]$Source)
$tokens = $null
$errors = $null
$null = [System.Management.Automation.Language.Parser]::ParseInput([IO.File]::ReadAllText($Source), [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw ($errors | Out-String) }
''', encoding="utf-8")
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(parser), str(source)],
                   capture_output=True, check=True, timeout=60)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows signing certificate preflight")
def test_native_preflight_does_not_accept_an_untrusted_certificate(signing, tmp_path):
    created = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "(New-SelfSignedCertificate -Type CodeSigningCert "
         "-Subject 'CN=ScienceMate isolated preflight test' "
         "-CertStoreLocation Cert:\\CurrentUser\\My -NotAfter (Get-Date).AddDays(1)).Thumbprint"],
        capture_output=True, check=True, timeout=60)
    thumbprint = created.stdout.decode("ascii").strip()
    try:
        # Local unreachable TSA keeps this negative test independent of public services.
        certificate = signing.SigningCertificate(thumbprint=thumbprint, timestamp="http://127.0.0.1:1")
        with pytest.raises(SystemExit, match="Signature verification failed"):
            signing.preflight_certificate(certificate)
    finally:
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "Remove-Item ('Cert:\\CurrentUser\\My\\' + $env:AFS_TEST_CERT) -DeleteKey"],
            env={**os.environ, "AFS_TEST_CERT": thumbprint},
            capture_output=True, check=True, timeout=60)

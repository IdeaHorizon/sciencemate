"""The production backtracking shapes run only in hard-bounded QA children."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from app.services import redaction


def test_many_json_tokens_do_not_repeat_disk_discovery_or_cache_credentials(monkeypatch):
    from app.services import harness_imports
    from app.services.session_diagnostics import Redactor

    first = Redactor(["ordinary-credential-one"])
    second = Redactor(["ordinary-credential-two"])
    original = harness_imports.harness_root
    lookups = []

    def counted():
        lookups.append(1)
        return original()

    monkeypatch.setattr(harness_imports, "harness_root", counted)
    redaction._literal_redactor.cache_clear()
    for scrub, value in [(first, "ordinary-credential-one"), (second, "ordinary-credential-two")]:
        row = json.dumps({"kind": "tool_result", "output": value, "password": "synthetic-password"})
        data, count = scrub((row + "\n").encode() * 1000)
        assert count == 2000 and data.count(b"tool_result") == 1000
        assert value.encode() not in data and b"synthetic-password" not in data
    assert len(lookups) <= 1


def test_valid_arrays_and_escaped_json_keep_data_and_remove_actual_sensitive_fields():
    nested = {'contents': [r'\"' * 16000, json.dumps({'password': 'private-value-42', 'evidence': '原始科学文字'})],
              'meta': {'token': {'anything': 'another-private-42'}},
              'encoded': 'prefix: ' + json.dumps({'authorization': 'non-shaped-42'})}
    safe, hits = redaction.scrub_secrets_in_text(json.dumps(nested, ensure_ascii=False))
    value = json.loads(safe)
    assert value['contents'][0] == nested['contents'][0]
    assert json.loads(value['contents'][1])['evidence'] == '原始科学文字'
    assert value['meta']['token'] == redaction.REDACTED
    assert all(secret not in safe for secret in ['private-value-42', 'another-private-42', 'non-shaped-42'])
    assert hits >= 3


@pytest.mark.parametrize('fragment', [
    '{"password":"private-value-42',
    '{"password":"\\uZZZZprivate-value-42"}',
    '{"pass\\u0077ord":"private-value-42"}',
    '{"content":"{\\"password\\":\\"private-value-42"}',
])
def test_damaged_fragments_never_fall_back_to_unredacted_original(fragment):
    safe, hits = redaction.scrub_secrets_in_text(fragment)
    assert 'private-value-42' not in safe and hits


def test_decoded_literals_shapes_and_unclosed_pem_stay_covered():
    original = 'credential-with-no-special-shape-42'
    data = json.dumps({'contents': [json.dumps({'value': original}),
                                  'Bearer abcdefghijklmnopqrstuv',
                                  '-----BEGIN RSA PRIVATE KEY-----\nSYNTHETICPRIVATEBODY']})
    # Literal credentials are also checked after decoding escaped JSON.
    safe, _ = redaction.scrub_secrets_in_text(data, known_secrets=(original,))
    assert original not in safe and 'abcdefghijklmnopqrstuv' not in safe
    assert 'SYNTHETICPRIVATEBODY' not in safe
    assert redaction.DEFAULT_REDACTION_POLICY.sanitize('-----BEGIN RSA PRIVATE KEY-----\nBODY').value == redaction.REDACTED


def test_configured_literal_equal_to_sensitive_key_cannot_hide_its_value():
    from app.services.session_diagnostics import Redactor
    safe, hits = Redactor(('password',))(b'{"password":"otherwise-unrecognisable-value-42"}')
    assert b'otherwise-unrecognisable-value-42' not in safe and hits
    assert b'password' not in safe


def test_escaped_keys_redact_decoded_literals_without_hiding_sensitive_value_identity():
    from app.services.session_diagnostics import Redactor
    secret = 'credential-unshaped-qa-42'
    source = b'{"\\u0063redential-unshaped-qa-42":"ordinary","pass\\u0077ord":"private-value-42"}'
    safe, hits = Redactor((secret, 'password'))(source)
    decoded = json.loads(safe)
    assert secret not in decoded and 'password' not in decoded
    assert 'private-value-42' not in decoded.values()
    assert decoded[redaction.REDACTED] == redaction.REDACTED and hits >= 3


def test_failure_or_budget_never_releases_raw_input(monkeypatch):
    monkeypatch.setattr(redaction, 'MAX_TEXT_REDACTION_CHARS', 8)
    assert redaction.scrub_secrets_in_text('unknown-private-text-42') == (redaction.REDACTED, 1)
    monkeypatch.setattr(redaction, '_scrub_text', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('failure')))
    assert redaction.scrub_secrets_in_text('unknown-private-text-42') == (redaction.REDACTED, 1)


def test_real_png_pdf_and_nonsensitive_broken_quotations_keep_their_original_bytes():
    import struct
    import zlib
    from app.services.session_diagnostics import Redactor

    def chunk(kind, data):
        return struct.pack('!I', len(data)) + kind + data + struct.pack('!I', zlib.crc32(kind + data))

    # Valid 34-pixel RGB PNG: width intentionally includes an unmatched 0x22.
    png = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('!2I5B', 34, 1, 8, 2, 0, 0, 0))
           + chunk(b'IDAT', zlib.compress(b'\0' + b'\x12\x34\x56' * 34)) + chunk(b'IEND', b''))
    stream = b'BT /F1 12 Tf 10 10 Td (ordinary " unfinished quotation) Tj ET'
    objects = [b'<</Type/Catalog/Pages 2 0 R>>', b'<</Type/Pages/Kids[3 0 R]/Count 1>>',
               b'<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]/Contents 4 0 R>>',
               b'<</Length ' + str(len(stream)).encode() + b'>>\nstream\n' + stream + b'\nendstream']
    pdf, offsets = b'%PDF-1.4\n', [0]
    for i, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += str(i).encode() + b' 0 obj\n' + obj + b'\nendobj\n'
    xref = len(pdf)
    pdf += b'xref\n0 5\n0000000000 65535 f \n'
    pdf += b''.join(f'{offset:010d} 00000 n \n'.encode() for offset in offsets[1:])
    pdf += b'trailer\n<</Size 5/Root 1 0 R>>\nstartxref\n' + str(xref).encode() + b'\n%%EOF\n'
    redact = Redactor(())
    for original in (png, pdf, b'ordinary log: "unfinished non-sensitive quotation',
                     b'[INFO] ordinary log: "unfinished non-sensitive quotation',
                     b'ordinary log: "invalid \\q quotation"'):
        assert redact(original) == (original, 0)


def test_old_quadratic_shapes_finish_inside_an_external_child_deadline():
    code = r'''
import json
from app.services.redaction import scrub_secrets_in_text, scrub_secret_values
array = json.dumps({'contents': [r'\"' * 24000]})
safe, hits = scrub_secrets_in_text(array)
assert safe == array and hits == 0
fragment = r'\"' * 40000
safe, _ = scrub_secrets_in_text(fragment)
assert safe == fragment
pem = '-----BEGIN X PRIVATE KEY-----\n' * 15000 + 'SYNTHETIC-BODY'
safe, _ = scrub_secret_values(pem)
assert 'SYNTHETIC-BODY' not in safe
print('bounded')
'''
    child = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True,
                           timeout=8, cwd=Path(__file__).parents[1], env=dict(os.environ))
    assert child.returncode == 0, child.stderr
    assert child.stdout.strip() == 'bounded'

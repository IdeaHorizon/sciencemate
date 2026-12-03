"""Framework font/audit helpers must not break a valid module's future imports."""
import pytest
from core.python_source import prepend


@pytest.mark.parametrize("source", [
    'from __future__ import annotations\nx: Unknown = 1\n',
    '"""中文模块文档"""\nfrom __future__ import annotations\nx: Unknown = 1\n',
    'from __future__ import annotations; x: Unknown = 1\n',
    '# source header\nfrom __future__ import annotations # keep\nx: Unknown = 1\n',
])
def test_injection_keeps_docstring_future_semantics_and_code(source):
    namespace = {}
    exec(prepend(source, 'helper_ran = True'), namespace)
    assert namespace['x'] == 1 and namespace['__annotations__']['x'] == 'Unknown'
    assert namespace['helper_ran'] is True
    if '模块文档' in source:
        assert namespace['__doc__'] == '中文模块文档'


def test_real_matplotlib_font_injection_still_compiles_future_module():
    from shared.tools.library.python_exec import _with_matplotlib_font_preamble
    source = 'from __future__ import annotations\nimport matplotlib\nx: Unknown = 1\n'
    namespace = {}
    exec(_with_matplotlib_font_preamble(source), namespace)
    assert namespace['__annotations__']['x'] == 'Unknown'

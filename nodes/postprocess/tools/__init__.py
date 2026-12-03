"""Register rendering and optional inspection tools.

Python and SVG rendering preserve actual source, code and output identities with
mechanical observations. A configured visual role makes inspect_figure available;
rendering never invokes it implicitly. Domain skills are available through
list_skills/load_skill; execution uses the shared scoped Python runtime.
"""

from . import figure  # noqa: F401
from . import illustration  # noqa: F401  # SVG 轨（AutoFigure 移植）：render_illustration / enhance_figure

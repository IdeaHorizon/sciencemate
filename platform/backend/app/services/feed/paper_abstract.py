"""Plain text for paper cards and their shared translation cache."""

import html
import re

# Same bound as LiteratureTranslatePaperIn. Line clamping belongs to the list.
MAX_ABSTRACT_CHARS = 50_000

_HEADING = re.compile(r"<(?:jats:)?title>\s*abstract\s*</(?:jats:)?title>", re.I)
_ALTERNATIVES = re.compile(
    r"<(?:jats:)?alternatives\b[^>]*>.*?</(?:jats:)?alternatives>", re.I | re.S
)
_TEX = re.compile(r"<(?:jats:)?tex-math\b[^>]*>(.*?)</(?:jats:)?tex-math>", re.I | re.S)
_SCRIPT = re.compile(
    r"<(?:jats:)?(sub|sup)>\s*([0-9+−=()\-]+)\s*</(?:jats:)?\1>", re.I
)
_DIGITS = {
    "sub": str.maketrans("0123456789+−-=()", "₀₁₂₃₄₅₆₇₈₉₊₋₋₌₍₎"),
    "sup": str.maketrans("0123456789+−-=()", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻⁼⁽⁾"),
}
# Only match a tag, never a comparison such as "$a < b$ and $b > 0$".
_TAG = re.compile(r"</?[a-zA-Z][\w:.-]*(?:\s+[\w:.-]+\s*=[^<>]*)?\s*/?>")


def _prefer_tex(match: re.Match[str]) -> str:
    # JATS often supplies both TeX and MathML for the very same equation.
    tex = _TEX.search(match[0])
    if not tex or not tex[1].strip():
        return match[0]
    value = tex[1].strip()
    return value if value.startswith(("$", r"\(", r"\[")) else rf"\({value}\)"


def paper_abstract(raw: object) -> str:
    text = str(raw or "")
    text = _HEADING.sub("", text)
    text = _ALTERNATIVES.sub(_prefer_tex, text)
    text = _SCRIPT.sub(lambda m: m[2].translate(_DIGITS[m[1].lower()]), text)
    text = " ".join(html.unescape(_TAG.sub(" ", text)).split())
    text = re.sub(r" (?=\$\$\^[-+−])|(?<=\() (?=\$\$)|(?<=\$\$) (?=[),.])", "", text)
    # Pretty-printed JATS separates isotope mass numbers and chemical subscripts.
    text = re.sub(r"(?<=\w) (?=[₀-₉])", "", text)
    text = re.sub(r"δ *([⁰¹²³⁴⁵⁶⁷⁸⁹]+) *(?=[A-Z])", r"δ\1", text)
    text = re.sub(r"\bn (?=C[₀-₉])", "n", text)
    text = re.sub(r"\bn ?([-‐‑]) ?(?=alk[a-z])", r"n\1", text)
    return text[:MAX_ABSTRACT_CHARS]

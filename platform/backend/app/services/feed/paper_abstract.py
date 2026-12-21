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
    r"<(?:jats:)?(sub|sup)>\s*([0-9+−=()x./‐–\-]{1,32})\s*</(?:jats:)?\1>", re.I
)
_DIGITS = {
    "sub": str.maketrans("0123456789+−-=()", "₀₁₂₃₄₅₆₇₈₉₊₋₋₌₍₎"),
    "sup": str.maketrans("0123456789+−-=()", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻⁼⁽⁾"),
}
# Only match a tag, never a comparison such as "$a < b$ and $b > 0$".
_TAG = re.compile(r"</?[a-zA-Z][\w:.-]*(?:\s+[\w:.-]+\s*=[^<>]*)?\s*/?>")

# Publisher landing pages occasionally supply one of these *instead* of an
# abstract. Match the entire field only, never boilerplate within a paper.
_NOT_ABSTRACT = re.compile(
    r"Data sharing not applicable to this article as no datasets were generated or analy[sz]ed during the current study\."
    r"|The data that support the findings of this study are available (?:on request )?from the corresponding author"
    r"(?: upon reasonable request)?\.(?: The data are not publicly available due to privacy or ethical restrictions\.)?"
    r"|Editor-in-Chief['’]s Note: .{1,350}extended abstracts?.{1,250}this special issue\."
    r"|The [^.]{1,100} Society \([A-Z]+\) connects .{1,350}Join us in our mission [^.]+\."
    r"|The [^.]{1,120}Association [^.]+, founded in \d{4}, is a worldwide independent organi[sz]ation of [^.]+\.",
    re.I,
)
_LANGUAGE_FIELD = re.compile(r"""\{\s*(['"])(?:en|zh|fr|de|es)\1\s*:\s*(['"])((?:(?!\2)[^\\]|\\.)*)\2\s*\}""")
_MISDECODED = re.compile(r"Ã[\x80-\xbf]|Â[°±µ]|â€[˜™œ“”¦]|âˆ’")


def _decode_character(match: re.Match[str]) -> str:
    try:
        return match[0].encode("cp1252").decode("utf-8")
    except UnicodeError:
        return match[0]


def clean_abstract_text(text: str) -> str:
    """Also safe on legacy plain text. Never infer missing symbols from U+FFFD."""
    if text.startswith("{"):
        field = _LANGUAGE_FIELD.fullmatch(text)
        if field:
            text = field[3].replace("\\" + field[2], field[2])
    if len(text) <= 650 and _NOT_ABSTRACT.fullmatch(text):
        return ""
    if "Ã" in text or "â" in text or "Â" in text:
        text = _MISDECODED.sub(_decode_character, text)
    return text


def _prefer_tex(match: re.Match[str]) -> str:
    # JATS often supplies both TeX and MathML for the very same equation.
    tex = _TEX.search(match[0])
    if not tex or not tex[1].strip():
        return match[0]
    value = tex[1].strip()
    return value if value.startswith(("$", r"\(", r"\[")) else rf"\({value}\)"


def _script_text(match: re.Match[str]) -> str:
    tag, value = match[1].lower(), match[2]
    # Fractions and decimal subscripts have no complete Unicode rendering.
    # Keep the entire expression together for the card typesetter.
    if re.search(r"[.x/X]", value):
        operator = "_" if tag == "sub" else "^"
        return r"\(" + operator + "{" + value.replace("‐", "-").replace("–", "-") + r"}\)"
    return value.replace("‐", "-").replace("–", "-").translate(_DIGITS[tag])


def paper_text(raw: object) -> str:
    text = str(raw or "")
    text = _HEADING.sub("", text)
    text = _ALTERNATIVES.sub(_prefer_tex, text)
    text = _SCRIPT.sub(_script_text, text)
    text = " ".join(html.unescape(_TAG.sub(" ", text)).split())
    # A second representation uses &lt;sub&gt; in JATS. Only interpret
    # numeric scripts here, not arbitrary unescaped markup.
    if "<" in text:
        text = _SCRIPT.sub(_script_text, text)
    text = re.sub(r" (?=\$\$\^[-+−])|(?<=\() (?=\$\$)|(?<=\$\$) (?=[),.])", "", text)
    # Pretty-printed JATS separates isotope mass numbers and chemical subscripts.
    text = re.sub(r"(?<=\w) (?=[₀-₉]|\\\(_\{)", "", text)
    text = re.sub(r"(?<=\w) (?=[⁺⁻⁽]|[⁰¹²³⁴⁵⁶⁷⁸⁹]+[⁺⁻])", "", text)
    text = re.sub(r"([₀-₉]|\\\(_\{[^{}]{1,32}\}\\\)) (?=[A-Z](?:[a-z]?(?:[₀-₉A-Z]|\\\(_)|\b))", r"\1", text)
    text = re.sub(r"(?<!\w)([⁰¹²³⁴⁵⁶⁷⁸⁹]{1,3}) (?=[A-Z][a-z]?\b)", r"\1", text)
    text = re.sub(r"δ *([⁰¹²³⁴⁵⁶⁷⁸⁹]+) *(?=[A-Z])", r"δ\1", text)
    text = re.sub(r"\bn (?=C[₀-₉])", "n", text)
    text = re.sub(r"\bn ?([-‐‑]) ?(?=alk[a-z])", r"n\1", text)
    return text


def paper_abstract(raw: object) -> str:
    return clean_abstract_text(paper_text(raw))[:MAX_ABSTRACT_CHARS]

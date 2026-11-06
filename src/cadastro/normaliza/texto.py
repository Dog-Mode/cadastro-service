"""Safe normalization: pure functions that never discard the original value.

Canonical version (plan D9), ported from ``etl/src/etl_materiais/normalize.py``; the ETL switches to
this module in plan step 15, so the two never diverge.

Each normalizer returns the normalized value and the rule that produced it, or ``None`` as the
rule when the value did not change. The caller logs the transformation; the original stays in
the raw tables.
"""

import re
import unicodedata

# Rule identifiers recorded in the ``transformacao`` table.
RULE_TEXT = "TEXTO: maiusculas, sem acento, espacos colapsados (PDM regra 3)"
RULE_REF = "REFERENCIA: apenas maiusculas e trim; hifens, barras e sufixos preservados"
RULE_NCM = "NCM: 8 digitos formatados como 0000.00.00 (PDM regra 12)"
RULE_UNIT = "UNIDADE: grafia alternativa da mesma unidade, sem conversao de quantidade"

# Only spellings of the same unit. Packaging units need a registered factor and are never mapped.
UNIT_SYNONYMS: dict[str, str] = {
    "PC": "PC",
    "PCA": "PC",
    "PÇ": "PC",
    "UN": "PC",
    "M": "M",
    "MT": "M",
    "MTS": "M",
    "PR": "PR",
    "PAR": "PR",
    "KG": "KG",
    "L": "L",
    "LT": "L",
}
PACKAGING_UNITS: frozenset[str] = frozenset({"CX", "CT", "JG", "RL", "BR", "GL", "BD"})

_WS = re.compile(r"\s+")
_NON_DIGIT = re.compile(r"\D")


def strip_accents(text: str) -> str:
    """Remove diacritics and cedilla, keeping every other character."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize_text(value: str | None) -> tuple[str | None, str | None]:
    """Uppercase, strip accents and collapse whitespace; punctuation is kept.

    Args:
        value: Original text.

    Returns:
        ``(normalized, rule)``; ``rule`` is ``None`` when nothing changed.
    """
    if value is None:
        return None, None
    normalized = _WS.sub(" ", strip_accents(value).upper()).strip()
    return normalized, (RULE_TEXT if normalized != value else None)


def normalize_reference(value: str | None) -> tuple[str | None, str | None]:
    """Uppercase and trim a manufacturer reference without touching any character in it."""
    if value is None:
        return None, None
    normalized = value.strip().upper()
    return normalized, (RULE_REF if normalized != value else None)


def normalize_ncm(value: str | None) -> tuple[str | None, str | None, bool]:
    """Format an NCM with exactly 8 digits as ``0000.00.00``.

    Args:
        value: NCM as written in the source.

    Returns:
        ``(normalized, rule, valid_format)``. Values without exactly 8 digits are returned
        stripped and unchanged, with ``valid_format`` False.
    """
    if value is None or not value.strip():
        return None, None, False
    raw = value.strip()
    if not re.fullmatch(r"[\d.\s]+", raw):
        return raw, None, False
    digits = _NON_DIGIT.sub("", raw)
    if len(digits) != 8:
        return raw, None, False
    normalized = f"{digits[:4]}.{digits[4:6]}.{digits[6:]}"
    return normalized, (RULE_NCM if normalized != value else None), True


def normalize_unit(value: str | None) -> tuple[str | None, str | None]:
    """Map alternative spellings of a unit to the PDM code; anything else is kept as is.

    Args:
        value: Unit of measure as written in the source.

    Returns:
        ``(normalized, rule)``; packaging and unknown units come back uppercased only.
    """
    if value is None or not value.strip():
        return None, None
    key = value.strip().upper()
    if key in UNIT_SYNONYMS:
        normalized = UNIT_SYNONYMS[key]
        return normalized, (RULE_UNIT if normalized != value else None)
    return key, (RULE_TEXT if key != value else None)

"""Deterministic class heuristic: first layer of CLASSIFICA (plan D18).

Ported from ``etl/src/etl_materiais/pdm.py`` (search text with abbreviation expansion and the
noun + qualifier phrase match). It decides only when exactly one class matches; it never concludes
SERVICO or FORA_DO_PDM, which are left to the LLM layer.
"""

import logging
import re
from dataclasses import dataclass

from cadastro.normaliza.texto import normalize_text
from cadastro.pdm.modelo import CLASSES_GUARDA_CHUVA, Pdm

logger = logging.getLogger(__name__)

_CLASS_FILTRO = "PDM100"

# Only the qualifier tokens of a phrase must appear within this many leading tokens of the
# description; descriptions put the noun and qualifier first, and searching further away
# picks up words from the application text ("PARA BOMBA ...").
_QUALIFIER_WINDOW = 8

# Token expansions used only to build the search text; the stored description is never touched.
_TOKEN_EXPANSIONS: dict[str, str] = {
    "PARAF": "PARAFUSO",
    "SEXT": "SEXTAVADO",
    "SEXTAVADA": "SEXTAVADO",
    "ALLEN": "SEXTAVADO INTERNO",
    "HEXAGONAL": "SEXTAVADO",
    "INT": "INTERNO",
    "RIG": "RIGIDO",
    "VALV": "VALVULA",
    "ESF": "ESFERA",
    "GAV": "GAVETA",
    "MANG": "MANGUEIRA",
    "HIDR": "HIDRAULICA",
    "JTA": "JUNTA",
    "ELETR": "ELETRODO",
    "FILT": "FILTRO",
    "MANOM": "MANOMETRO",
    "ARR": "ARRUELA",
    "FLG": "FLANGE",
    "DISJ": "DISJUNTOR",
    "CONTACTOR": "CONTATOR",
    "LAMP": "LAMPADA",
    "SEG": "SEGURANCA",
    "EPI": "SEGURANCA",
}
# Expansions that are only safe in noun position: mid-text "T", "COR" or "PCA" mean other things
# (PCA as a unit is "peca"; as a leading noun in FIX01 it abbreviates PORCA).
_HEAD_EXPANSIONS: dict[str, str] = {
    "ROL": "ROLAMENTO",
    "RET": "RETENTOR",
    "COTOV": "COTOVELO",
    "COR": "CORREIA",
    "CONT": "CONTATOR",
    "PCA": "PORCA",
    "T": "TE",
    "JOELHO": "COTOVELO",
    "CURVA": "COTOVELO",
    "CONDUTOR": "CABO ELETRICO",
    "BOTINA": "CALCADO SEGURANCA",
    "ORING": "ANEL O-RING",
    "O-RING": "ANEL O-RING",
}
_PHRASE_EXPANSIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bAUTO[- ]COMPENSADOR\b"), "AUTOCOMPENSADOR"),
    (re.compile(r"\bO[- ]RING\b"), "O-RING"),
    (re.compile(r"^ELEMENTO FILTRANTE\b"), "FILTRO"),
)
# Legacy consolidation marker written into the description: "NAO UTILIZAR - USAR COD 12345678 -".
OBSOLETE_MARKER = re.compile(
    r"^\s*NAO\s+(?:UTILIZAR|USAR)\b[\s\-:,]*(?:USAR\s+)?(?:O\s+)?(?:COD(?:IGO)?\.?\s*:?\s*(\d+))?"
    r"[\s\-:,]*"
)
# Dots and commas stay inside tokens: "8.8", "1.1/4POL" and "M12X1,5" are single values.
_TOKEN_SPLIT = re.compile(r"[^A-Z0-9/#\-.,]+")


@dataclass(frozen=True)
class ClassProposal:
    """Outcome of the class heuristic for one description."""

    id_pdm: str | None
    phrase: str | None
    rule: str
    candidates: tuple[str, ...] = ()


def search_text(description: str) -> str:
    """Build the search text: normalized description with abbreviations expanded."""
    text, _ = normalize_text(description)
    text = OBSOLETE_MARKER.sub("", text or "")
    for pattern, replacement in _PHRASE_EXPANSIONS:
        text = pattern.sub(replacement, text)
    tokens = [t.strip("-.,") for t in _TOKEN_SPLIT.split(text)]
    tokens = [t for t in tokens if t]
    if not tokens:
        return ""
    head = _HEAD_EXPANSIONS.get(tokens[0], _TOKEN_EXPANSIONS.get(tokens[0], tokens[0]))
    return " ".join([head, *(_TOKEN_EXPANSIONS.get(t, t) for t in tokens[1:])])


class HeuristicaClasse:
    """Noun + qualifier phrases of every class, built once from the PDM."""

    def __init__(self, pdm: Pdm) -> None:
        """Build the phrase table.

        Args:
            pdm: The PDM.
        """
        self._pdm = pdm
        self._phrases: list[tuple[tuple[str, ...], str]] = []
        for c in pdm.classes.values():
            if c.id_pdm in CLASSES_GUARDA_CHUVA:
                for noun in c.substantivos:
                    self._phrases.append((tuple(search_text(noun).split()), c.id_pdm))
                continue
            # Noun and qualifier go through search_text together so head-only expansions
            # never fire on the qualifier ("ANEL O-RING" must not become "ANEL ANEL O-RING").
            if c.id_pdm == _CLASS_FILTRO or not c.qualificador:
                phrase = search_text(c.substantivo or "")
            else:
                phrase = search_text(f"{c.substantivo} {c.qualificador}")
            if phrase:
                self._phrases.append((tuple(phrase.split()), c.id_pdm))

    def _group(self, id_pdm: str) -> str | None:
        c = self._pdm.classe(id_pdm)
        return c.grupo_mercadoria if c else None

    def propose(self, description: str | None, grupo: str | None = None) -> ClassProposal:
        """Propose a PDM class from a description.

        The first token must equal the phrase noun and the remaining phrase tokens must appear
        among the leading tokens. The longest matching phrase wins; a tie between classes is
        reported as ambiguous instead of guessed. When only the bare noun matched and a sibling
        class with the same noun belongs to the record's commodity group (bare "LUVA" in EPI01),
        the result is also ambiguous: the group hints at the sibling but does not prove it.

        Args:
            description: Long (or short) description, or the request text.
            grupo: Commodity group of the record, used only to detect the ambiguity above.

        Returns:
            The proposal; ``id_pdm`` is None when nothing or more than one class matched.
        """
        tokens = search_text(description or "").split()
        if not tokens:
            return ClassProposal(None, None, "SEM DESCRICAO")
        window = set(tokens[:_QUALIFIER_WINDOW])
        same_noun = [(p, c) for p, c in self._phrases if p[0] == tokens[0]]
        if not same_noun:
            return ClassProposal(None, None, f"SUBSTANTIVO NAO RECONHECIDO: {tokens[0]}")
        matches = [(p, c) for p, c in same_noun if all(t in window for t in p[1:])]
        if not matches:
            return ClassProposal(
                None,
                None,
                f"QUALIFICADOR NAO IDENTIFICADO: {tokens[0]}",
                tuple(sorted({c for _, c in same_noun})),
            )
        best_len = max(len(p) for p, _ in matches)
        best = {(" ".join(p), c) for p, c in matches if len(p) == best_len}
        best_classes = tuple(sorted({c for _, c in best}))
        if len(best_classes) > 1:
            return ClassProposal(None, None, "CLASSE AMBIGUA", best_classes)
        phrase = sorted(p for p, _ in best)[0]
        chosen = best_classes[0]
        if best_len == 1 and grupo and self._group(chosen) != grupo:
            siblings = {c for _, c in same_noun if c != chosen and self._group(c) == grupo}
            if siblings:
                return ClassProposal(
                    None, None, "CLASSE AMBIGUA (grupo indica outra classe)",
                    tuple(sorted({chosen, *siblings})),
                )
        return ClassProposal(chosen, phrase, f"FRASE PDM: {phrase}")

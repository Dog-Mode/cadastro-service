"""In-memory PDM built from the ``pdm_*`` tables (or from a test fixture with the same rows)."""

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from cadastro.store.snapshot import Connection as AsyncConnection

logger = logging.getLogger(__name__)

PDM_SOBRESSALENTES = "PDM110"
PDM_CONEXOES = "PDM050"
CLASSES_GUARDA_CHUVA = (PDM_SOBRESSALENTES, PDM_CONEXOES)


@dataclass(frozen=True)
class AtributoPdm:
    """One row of the ATRIBUTOS sheet."""

    atributo: str
    ordem: int
    obrigatorio: bool
    quando_se_aplica: str | None
    formato: str | None
    valores_permitidos: tuple[str, ...] | None


@dataclass(frozen=True)
class RegraNcm:
    """One row of NCM_REFERENCIA."""

    ncm: str
    regra: str | None


@dataclass
class ClassePdm:
    """A PDM class with its attributes and expected NCMs."""

    id_pdm: str
    substantivo: str | None
    qualificador: str | None
    grupo_mercadoria: str | None
    unidade_padrao: str | None
    criterio_identidade: str | None
    atributos: list[AtributoPdm] = field(default_factory=list)
    ncm: list[RegraNcm] = field(default_factory=list)
    substantivos: list[str] = field(default_factory=list)

    @property
    def por_referencia(self) -> bool:
        """True for classes identified by manufacturer + part number (PDM rule 9)."""
        return (self.criterio_identidade or "").upper().startswith("REFERENCIA")

    @property
    def ncms(self) -> frozenset[str]:
        """Every NCM accepted for the class."""
        return frozenset(r.ncm for r in self.ncm)

    def atributo(self, nome: str) -> AtributoPdm | None:
        """Attribute definition by name."""
        return next((a for a in self.atributos if a.atributo == nome), None)


@dataclass
class Pdm:
    """Whole PDM: classes, allowed units."""

    classes: dict[str, ClassePdm]
    unidades: frozenset[str]

    @classmethod
    def de_linhas(
        cls,
        classes: Iterable[dict[str, Any]],
        atributos: Iterable[dict[str, Any]],
        ncms: Iterable[dict[str, Any]],
        unidades: Iterable[str],
        substantivos: Iterable[dict[str, Any]],
    ) -> "Pdm":
        """Build the PDM from table rows.

        Args:
            classes: ``pdm_classe`` rows.
            atributos: ``pdm_atributo`` rows (``valores_permitidos`` as a list or None).
            ncms: ``pdm_ncm`` rows.
            unidades: Allowed unit codes.
            substantivos: ``pdm_substantivo`` rows.

        Returns:
            The PDM.
        """
        mapa = {
            c["id_pdm"]: ClassePdm(
                id_pdm=c["id_pdm"],
                substantivo=c.get("substantivo"),
                qualificador=c.get("qualificador"),
                grupo_mercadoria=c.get("grupo_mercadoria"),
                unidade_padrao=c.get("unidade_padrao"),
                criterio_identidade=c.get("criterio_identidade"),
            )
            for c in classes
        }
        for a in atributos:
            if a["id_pdm"] in mapa:
                vp = a.get("valores_permitidos")
                mapa[a["id_pdm"]].atributos.append(
                    AtributoPdm(
                        atributo=a["atributo"],
                        ordem=int(a["ordem"]),
                        obrigatorio=bool(a["obrigatorio"]),
                        quando_se_aplica=a.get("quando_se_aplica"),
                        formato=a.get("formato"),
                        valores_permitidos=tuple(vp) if vp else None,
                    )
                )
        for n in ncms:
            if n["id_pdm"] in mapa:
                mapa[n["id_pdm"]].ncm.append(RegraNcm(ncm=n["ncm"], regra=n.get("regra")))
        for s in substantivos:
            if s["id_pdm"] in mapa:
                mapa[s["id_pdm"]].substantivos.append(s["substantivo_qualificador"])
        for c in mapa.values():
            c.atributos.sort(key=lambda a: a.ordem)
        return cls(classes=mapa, unidades=frozenset(unidades))

    def classe(self, id_pdm: str | None) -> ClassePdm | None:
        """Class by id, or None."""
        return self.classes.get(id_pdm or "")


async def carregar_pdm(conn: AsyncConnection) -> Pdm:
    """Read the PDM tables of the ``cadastro`` schema.

    Args:
        conn: Connection with dict rows.

    Returns:
        The PDM.
    """

    async def _todas(sql: str) -> list[dict[str, Any]]:
        return await (await conn.execute(sql)).fetchall()

    pdm = Pdm.de_linhas(
        await _todas("SELECT * FROM pdm_classe"),
        await _todas("SELECT * FROM pdm_atributo"),
        await _todas("SELECT id_pdm, ncm, regra FROM pdm_ncm ORDER BY id"),
        [r["unidade"] for r in await _todas("SELECT unidade FROM pdm_unidade")],
        await _todas("SELECT * FROM pdm_substantivo"),
    )
    logger.info("Loaded PDM with %d classes", len(pdm.classes))
    return pdm

"""Loads the shared domain allowlist (parent ``contracts/allowlist-dominios.v1.yaml``, plan D16)."""

import logging
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)


def carregar_allowlist(caminho: str) -> frozenset[str] | None:
    """Read the allowed source domains.

    Args:
        caminho: ``ALLOWLIST_DOMINIOS_PATH``; empty when the file is not available.

    Returns:
        Lowercase domains, or None when the file is not configured or cannot be read. With None,
        rule V-17 rejects every URL source (conservative: no external value is accepted unchecked).
    """
    if not caminho.strip():
        logger.warning("ALLOWLIST_DOMINIOS_PATH is empty: external URL sources will be rejected (V-17)")
        return None
    try:
        dados = yaml.safe_load(Path(caminho).read_text(encoding="utf-8")) or {}
        return frozenset(str(d["dominio"]).strip().lower() for d in dados.get("dominios", []))
    except (OSError, yaml.YAMLError, KeyError, TypeError, AttributeError) as e:
        logger.error("Could not read the domain allowlist at the configured path: %s", e)
        return None

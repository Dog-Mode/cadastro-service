"""The committed openapi.json matches the routes (regenerate it when a route changes)."""

import json
from pathlib import Path

from cadastro.app import create_app


def test_openapi_versionado_esta_atualizado(settings):
    atual = create_app(settings).openapi()
    versionado = json.loads((Path(__file__).parent.parent / "openapi.json").read_text(encoding="utf-8"))
    assert versionado == atual, "regenere openapi.json (veja AGENTS.md, Contracts)"


def test_nenhuma_rota_delete(settings):
    paths = create_app(settings).openapi()["paths"]
    assert not [p for p, ops in paths.items() if "delete" in ops]

"""Write openapi.json from the routes (no database or key needed)."""

import json
from pathlib import Path

from cadastro.app import create_app
from cadastro.settings import Settings

_FALSO = "nao-usado"

if __name__ == "__main__":
    settings = Settings(
        anthropic_api_key=_FALSO, internal_service_token=_FALSO, cadastro_database_url=_FALSO,
        cadastro_llm_model_classifica=_FALSO, cadastro_llm_model_extrai=_FALSO,
    )
    destino = Path(__file__).parent.parent / "openapi.json"
    destino.write_text(json.dumps(create_app(settings).openapi(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

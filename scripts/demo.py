"""Demo: send the fixed sample of real requests to a running service and print what happened.

Usage (service already running, worker on):
    CADASTRO_URL=http://127.0.0.1:8000 INTERNAL_SERVICE_TOKEN=... uv run python scripts/demo.py

It calls the service the way the gateway will: with ``X-Internal-Token`` and the forwarded identity
headers. It only reads and creates requests; it never writes materials.
"""

import json
import os
import sys
import time
from pathlib import Path

import httpx

_AMOSTRA = Path(__file__).parent.parent / "tests" / "fixtures" / "pedidos_amostra.json"
_FINAIS = {"AGUARDANDO_SOLICITANTE", "NA_FILA_CADASTRISTA", "CONCLUIDO", "DEVOLVIDO", "CANCELADO"}


def _headers(papel: str, usuario: str) -> dict[str, str]:
    return {"X-Internal-Token": os.environ["INTERNAL_SERVICE_TOKEN"], "X-User-Role": papel, "X-User-Id": usuario}


def main() -> int:
    """Run the demo; returns the process exit code."""
    if not os.environ.get("INTERNAL_SERVICE_TOKEN"):
        sys.stderr.write("Configure INTERNAL_SERVICE_TOKEN (o mesmo do serviço)\n")
        return 1
    base = os.environ.get("CADASTRO_URL", "http://127.0.0.1:8000")
    amostra = json.loads(_AMOSTRA.read_text(encoding="utf-8"))
    with httpx.Client(base_url=base, timeout=30) as api:
        ids = {}
        for p in amostra:
            corpo = {"canal": p["canal"], "texto": p["texto"]}
            if p["anexo"]:
                corpo["anexo"] = {"tipo": p["anexo_tipo"], "conteudo": p["anexo"]}
            r = api.post("/v1/pedidos", json=corpo, headers={**_headers("solicitante", "rafael"), "Idempotency-Key": f"demo-{p['id']}"})
            r.raise_for_status()
            ids[p["id"]] = r.json()["pedido_id"]
        prazo = time.monotonic() + 600
        resultado = {}
        while time.monotonic() < prazo and len(resultado) < len(ids):
            for origem, pid in ids.items():
                if origem not in resultado:
                    p = api.get(f"/v1/pedidos/{pid}", headers=_headers("cadastrista", "camila")).json()
                    if p["status"] in _FINAIS:
                        resultado[origem] = p
            time.sleep(2)
        print(f"{'pedido':14} {'status':24} {'fila':24} {'caminho':12} {'classe':8} saída")
        for origem, p in resultado.items():
            print(f"{origem:14} {p['status']:24} {p['fila'] or '-':24} {p['caminho'] or '-':12} {p['id_pdm'] or '-':8} {p['saida']}")
            if p.get("pergunta_pendente"):
                print("    pergunta:", p["pergunta_pendente"].replace("\n", " | "))
        faltam = set(ids) - set(resultado)
        if faltam:
            print("Ainda em processamento:", ", ".join(sorted(faltam)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

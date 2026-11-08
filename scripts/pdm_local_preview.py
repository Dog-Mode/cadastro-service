"""Loopback-only PDM preview using a challenge snapshot, not PostgreSQL or a fake ranker."""
import argparse
import json
import os
from types import SimpleNamespace
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import SecretStr
import uvicorn

from cadastro.api.rotas import router
from cadastro.api.erros import registrar_handlers
from cadastro.pdm.consulta import ConsultaPdm, semantic_factory
from cadastro.pdm.modelo import Pdm, ClassePdm, AtributoPdm, RegraNcm


def create_preview(snapshot: Path, token: str) -> FastAPI:
    data = json.loads(snapshot.read_text(encoding="utf-8"))
    classes = {}
    for c in data["classes"]:
        classes[c["id"]] = ClassePdm(c["id"], c["substantivo"], c["qualificador"], c["grupo"],
            c["unidade"], c["criterio"],
            [AtributoPdm(a["nome"], a["ordem"], a["obrigatorio"], a["quando"], a["formato"], tuple(a["valores"])) for a in c["atributos"]],
            [RegraNcm(n["ncm"], n["regra"]) for n in c["ncmOpcoes"]], c["substantivos"])
    consulta = ConsultaPdm(Pdm(classes, frozenset(c["unidade"] for c in data["classes"])),
        semantic_factory(os.environ.get("CADASTRO_PDM_SEMANTIC_MODEL", ""),
                         os.environ.get("CADASTRO_PDM_SEMANTIC_REVISION", ""),
                         query_prompt=os.environ.get("CADASTRO_PDM_SEMANTIC_QUERY_PROMPT", "")))
    consulta.schema = data
    consulta.classes = {c["id"]: c for c in data["classes"]}
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = SimpleNamespace(internal_service_token=SecretStr(token))
    app.state.consulta_pdm = consulta
    registrar_handlers(app)

    @app.middleware("http")
    async def readonly(request: Request, call_next):
        if request.method != "GET" or request.url.path not in ("/v1/pdm", "/v1/pdm/classes"):
            return JSONResponse({"erro":{"codigo":"PREVIEW_SOMENTE_LEITURA", "mensagem":"Preview PDM somente leitura", "detalhes":[]}},status_code=403)
        return await call_next(request)

    app.include_router(router)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--warm-semantic", action="store_true")
    args = parser.parse_args()
    token = os.environ.get("PDM_LOCAL_TEST_TOKEN")
    if not token:
        raise SystemExit("Configure PDM_LOCAL_TEST_TOKEN; never expose preview beyond loopback")
    app = create_preview(args.snapshot, token)
    if args.warm_semantic:
        if app.state.consulta_pdm._semantic_factory is None:
            raise SystemExit("Configure a semantic model before requesting warmup")
        app.state.consulta_pdm._fallback("warmup", 1)
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)

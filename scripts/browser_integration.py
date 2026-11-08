"""Disposable browser fixture: real Cadastro/DB/search/audit, explicitly scripted model responses.

Run only against a fresh disposable PostgreSQL. Default mode uses scripted responses without keys
or paid calls. Explicit --claude requires a model and permits at most three live model calls.
No catalog request or production data is used. The PDM subset comes from the challenge fixture.
"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

import psycopg
import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from banco_util import inserir_material, popular_pdm
from test_api import _PARAFUSO_VALORES
from test_orquestrador import VALVULA_TEXTO, _resposta_extrai, _valvula_attrs

from cadastro.app import create_app
from cadastro.llm.cliente import ClienteAnthropic
from cadastro.llm.falso import ClienteLLMFalso
from cadastro.settings import Settings
from cadastro.store.db import aplicar_migracoes, criar_pool


def fixture_model(pdm):
    def respond(stage, message, schema):
        text = message.lower()
        if stage == "classifica":
            request = text.split("<pedido>")[-1]
            family = (
                "PDM020"
                if "rolamento" in request
                else "PDM001"
                if "parafuso" in request
                else "PDM040"
            )
            if "notebook" in request:
                family = "FORA_DO_PDM"
            if "licen" in request:
                family = "SERVICO"
            return {
                "resultado": family,
                "substantivo": None,
                "familia_fora_pdm": "NOTEBOOK" if family == "FORA_DO_PDM" else None,
                "justificativa": "fixture de navegador",
            }
        if stage == "enriquece":
            return {
                "acao": "concluir",
                "fonte_id": None,
                "justificativa": "Extrair a linha literal do anexo ilustrativo",
                "resultados": [
                    {
                        "atributo": "VEDACAO",
                        "valor": "BORRACHA AMBOS LADOS",
                        "fonte_id": "anexo",
                        "trecho": "6206-2RSH VEDACAO: BORRACHA AMBOS LADOS",
                    }
                ],
            }
        if stage != "extrai_json":
            return None
        if "rolamento" in text:
            values = {
                "REFERENCIA": ("6206-2RSH", "6206-2RSH"),
                "FOLGA": ("NORMAL", "normal"),
            }
            result = _resposta_extrai(pdm, "PDM020", values)
            result["fabricante"], result["referencia_fabricante"] = "SKF", "6206-2RSH"
            return result
        if "parafuso" in text:
            values = dict(_PARAFUSO_VALORES)
            if "8.8" in text:
                values["CLASSE RESISTENCIA"] = ("8.8", "8.8")
            return _resposta_extrai(pdm, "PDM001", values)
        return _resposta_extrai(pdm, "PDM040", _valvula_attrs(pdm))

    return respond


async def main(args):
    url = os.environ.get("CADASTRO_TEST_DATABASE_URL", "")
    state = os.environ.get("CADASTRO_TEST_ESTADO_URI", "")
    if state and not state.startswith("file://"):
        raise RuntimeError("Browser fixture accepts only a disposable local CSV archive")
    if not url and not state:
        raise RuntimeError(
            "Set CADASTRO_TEST_DATABASE_URL or CADASTRO_TEST_ESTADO_URI to disposable storage"
        )
    if not state:
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("CREATE SCHEMA IF NOT EXISTS cadastro")
    pool = await criar_pool(state or url)
    async with pool.connection() as conn:
        await aplicar_migracoes(conn)
        existing = await (
            await conn.execute("SELECT count(*) AS n FROM material")
        ).fetchone()
        if existing["n"]:
            raise RuntimeError(
                "Refusing to seed a nonempty database; use a fresh test container"
            )
    pdm = await popular_pdm(pool)
    await inserir_material(
        pool,
        "10293847",
        VALVULA_TEXTO.upper(),
        "PDM040",
        {name: value for name, (value, _) in _valvula_attrs(pdm).items()},
        ncm="8481.80.95",
    )
    await inserir_material(
        pool,
        "4001",
        "ROLAMENTO SKF 6206-2RSH FOLGA NORMAL",
        "PDM020",
        {
            "REFERENCIA": "6206-2RSH",
            "FOLGA": "NORMAL",
            "VEDACAO": "BORRACHA AMBOS LADOS",
        },
        fabricante="SKF",
        referencia="6206-2RSH",
        ncm="8482.10.10",
    )
    async with pool.connection() as conn:
        # Explicit test table permits persistence validation; not an official fiscal-table claim.
        for code in ("7318.15.00", "8482.10.10", "8481.80.95"):
            await conn.execute(
                "INSERT INTO ncm_oficial (codigo, descricao, inicio_vigencia, arquivo_origem) "
                "VALUES (%s, 'FIXTURE DE TESTE', current_date, 'fixture-browser')",
                (code,),
            )
        await conn.execute(
            "INSERT INTO evidencia (entidade,chave,atributo,valor,fonte_tipo,fonte_documento,metodo,status) "
            "SELECT 'MATERIAL',codigo,atributo,valor_normalizado,'BASE','fixture ilustrativa do navegador',"
            "'extraido','CONFIRMADO' FROM material_atributo"
        )
    key = (
        os.environ.get("ANTHROPIC_API_KEY", "")
        if args.claude
        else "fake-offline-browser"
    )
    if args.claude and (not key or not args.modelo):
        raise RuntimeError(
            "Live verification requires ANTHROPIC_API_KEY and an explicit --modelo"
        )
    model = args.modelo if args.claude else "fake-browser"
    llm = (
        ClienteAnthropic(key, timeout_s=45, limite_chamadas=3, max_retries=0)
        if args.claude
        else ClienteLLMFalso(fixture_model(pdm))
    )
    settings = Settings(
        anthropic_api_key=key,
        internal_service_token="browser-integration-internal-token",
        cadastro_database_url="" if state else url,
        cadastro_estado_uri=state,
        cadastro_llm_model_classifica=model,
        cadastro_llm_model_extrai=model,
        cadastro_llm_model_enriquece=model,
        cadastro_enriquece_auditoria="logs/browser-integration/auditoria",
        cadastro_worker_intervalo_s=0.05,
        busca_timeout_s=15,
    )
    app = create_app(settings, pool=pool, llm=llm)
    try:
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=args.porta,
                log_level="warning",
                access_log=False,
            )
        )
        await server.serve()
    finally:
        await pool.close()
        if args.claude:
            await llm.fechar()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--porta", type=int, default=18088)
    parser.add_argument(
        "--claude",
        action="store_true",
        help="Explicit paid verification, three model calls maximum",
    )
    parser.add_argument("--modelo", default="")
    asyncio.run(main(parser.parse_args()))

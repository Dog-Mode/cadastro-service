"""API end to end over HTTP (httpx), with the database, the fake LLM and the search stub."""

import httpx
import pytest

from banco_util import inserir_material, linha, linhas, popular_pdm
from cadastro.app import create_app
from cadastro.llm.falso import ClienteLLMFalso
from cadastro.orquestrador.worker import processar_pendentes
from cadastro.portas import Portas
from cadastro.portas.stub import StubBusca, StubEnriquecimento
from conftest import TOKEN_TESTE, headers
from test_orquestrador import VALVULA_TEXTO, _resposta_extrai, _responder, _valvula_attrs

pytestmark = [pytest.mark.db, pytest.mark.asyncio(loop_scope="session")]

PARAFUSO_SEM_CLASSE = "parafuso sextavado m16 x 60 aco carbono zincado branco din 933"
_PARAFUSO_VALORES = {"ROSCA": ("METRICA GROSSA", "din 933"), "BITOLA": ("M16", "m16"), "COMPRIMENTO": ("60MM", "x 60"),
                     "MATERIAL": ("ACO CARBONO", "aco carbono"), "ACABAMENTO": ("ZINCADO BRANCO", "zincado branco"),
                     "NORMA": ("DIN 933", "din 933")}


@pytest.fixture
async def api(banco, settings):
    pdm = await popular_pdm(banco)
    extracoes = {
        VALVULA_TEXTO: _resposta_extrai(pdm, "PDM040", _valvula_attrs(pdm)),
        PARAFUSO_SEM_CLASSE + "\nComplemento": _resposta_extrai(
            pdm, "PDM001", {**_PARAFUSO_VALORES, "CLASSE RESISTENCIA": ("8.8", "8.8")}),
        PARAFUSO_SEM_CLASSE: _resposta_extrai(pdm, "PDM001", _PARAFUSO_VALORES),
    }
    llm = ClienteLLMFalso(_responder(pdm, extracoes))
    portas = Portas(busca=StubBusca(banco), enriquecimento=StubEnriquecimento())
    app = create_app(settings.model_copy(update={"cadastro_worker_ativo": False}), pool=banco, portas=portas, llm=llm)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as cliente:
            cliente.ctx = app.state.ctx
            yield cliente


def _user(usuario="rafael"):
    return headers("cadastrista", usuario)


def _cad():
    return headers("cadastrista", "camila")


async def _pedido(api, texto, chave=None, usuario="rafael"):
    h = {**_user(usuario), **({"Idempotency-Key": chave} if chave else {})}
    r = await api.post("/v1/pedidos", json={"canal": "PORTAL", "texto": texto}, headers=h)
    assert r.status_code == 202, r.text
    return r.json()["pedido_id"]


async def _processar(api):
    await processar_pendentes(api.ctx)


async def test_pedido_idempotente(api):
    a = await _pedido(api, "licença de software", chave="k1")
    b = await _pedido(api, "licença de software", chave="k1")
    assert a == b
    r = await api.post("/v1/pedidos", json={"canal": "EMAIL", "texto": "outro"}, headers={**_user(), "Idempotency-Key": "k1"})
    assert r.status_code == 409 and r.json()["erro"]["codigo"] == "IDEMPOTENCIA_CONFLITANTE"


async def test_user_pode_revisar_pedidos_de_outros_usuarios(api):
    pid = await _pedido(api, "licença de software")
    await _processar(api)
    meu = await api.get(f"/v1/pedidos/{pid}", headers=_user())
    assert meu.status_code == 200 and meu.json()["status"] == "DEVOLVIDO"
    assert (await api.get(f"/v1/pedidos/{pid}", headers=_user("outro"))).status_code == 200
    assert (await api.get(f"/v1/pedidos/{pid}", headers=_cad())).status_code == 200
    assert (await api.get("/v1/pedidos/NAO-EXISTE", headers=_cad())).status_code == 404


async def test_ciclo_falta_informacao_resposta_e_item_novo(api):
    pid = await _pedido(api, PARAFUSO_SEM_CLASSE)
    await _processar(api)
    p = (await api.get(f"/v1/pedidos/{pid}", headers=_user())).json()
    assert p["status"] == "AGUARDANDO_SOLICITANTE" and "CLASSE RESISTENCIA" in p["pergunta_pendente"]
    assert (await api.post(f"/v1/pedidos/{pid}/respostas", json={"resposta": "8.8"}, headers=_user("outro"))).status_code == 403
    r = await api.post(f"/v1/pedidos/{pid}/respostas", json={"resposta": "classe 8.8"}, headers=_user())
    assert r.status_code == 202 and r.json()["rodada"] == 2
    await _processar(api)
    p = (await api.get(f"/v1/pedidos/{pid}", headers=_user())).json()
    assert (p["status"], p["fila"], p["saida"]) == ("NA_FILA_CADASTRISTA", "ITEM_NOVO", "ITEM_NOVO")
    assert p["texto_original"] == PARAFUSO_SEM_CLASSE  # original preserved
    again = await api.post(f"/v1/pedidos/{pid}/respostas", json={"resposta": "x"}, headers=_user())
    assert again.status_code == 409


async def _item_novo_valvula(api):
    pid = await _pedido(api, VALVULA_TEXTO)
    await _processar(api)
    assert (await api.get(f"/v1/pedidos/{pid}", headers=_cad())).json()["fila"] == "ITEM_NOVO"
    return pid


async def test_fila_lista_pedido(api):
    pid = await _item_novo_valvula(api)
    r = await api.get("/v1/filas/ITEM_NOVO", headers=_cad())
    assert r.json()["total"] == 1 and r.json()["itens"][0]["pedido_id"] == pid
    assert (await api.get("/v1/filas/INEXISTENTE", headers=_cad())).status_code == 404
    assert (await api.get("/v1/filas/ITEM_NOVO", headers=_user())).status_code == 200


async def test_post_material_cria_valida_e_bloqueia_duplicado(api):
    pid = await _item_novo_valvula(api)
    corpo = {"pedido_id": pid, "unidade": "PC", "ncm": "8481.80.95"}
    r = await api.post("/v1/materiais", json=corpo, headers=_cad())
    assert r.status_code == 201, r.text
    codigo = r.json()["codigo"]
    assert r.json()["descricao_padrao"].startswith("VALVULA ESFERA; DIAMETRO NOMINAL: 2POL")
    m = (await api.get(f"/v1/materiais/{codigo}", headers=_user())).json()
    assert m["status"] == "ATIVO" and all(e["aprovador"] == "camila" for e in m["evidencias"])
    ev = await linha(api.ctx.pool, "SELECT tipo FROM outbox_evento WHERE chave = ?", (codigo,))
    assert ev["tipo"] == "material.criado"
    assert (await api.get(f"/v1/pedidos/{pid}", headers=_user())).json()["codigo_material"] == codigo
    # same identity again: the pipeline now finds it (JA_EXISTE); forcing a write is refused by V-14
    pid2 = await _pedido(api, VALVULA_TEXTO)
    await _processar(api)
    assert (await api.get(f"/v1/pedidos/{pid2}", headers=_cad())).json()["saida"] == "JA_EXISTE"


async def test_post_material_v14_conflito(api):
    pid = await _item_novo_valvula(api)
    attrs = {k: v for k, (v, _t) in _valvula_attrs(api.ctx.pdm).items()}
    await inserir_material(api.ctx.pool, "77777777", "VALVULA X", "PDM040", attrs)  # appeared after the decision
    r = await api.post("/v1/materiais", json={"pedido_id": pid, "unidade": "PC", "ncm": "8481.80.95"}, headers=_cad())
    assert r.status_code == 409 and r.json()["erro"]["codigo"] == "IDENTIDADE_JA_ATIVA"


@pytest.mark.parametrize(
    "extra, status, codigo",
    [
        ({"atributos": [{"atributo": "PASSAGEM", "valor": "REDUZIDA"}]}, 422, "FONTE_OBRIGATORIA"),
        ({"unidade": "CX"}, 422, "VALIDACAO_FALHOU"),
        ({"ncm": "7318.15.00"}, 422, "VALIDACAO_FALHOU"),
        ({"pdm_pendente": True, "descricao": "X"}, 422, "ENTRADA_INVALIDA"),
    ],
    ids=["correcao-sem-fonte", "unidade-errada", "ncm-de-outra-classe", "pdm-pendente-indevido"],
)
async def test_post_material_recusado(api, extra, status, codigo):
    pid = await _item_novo_valvula(api)
    r = await api.post("/v1/materiais", json={"pedido_id": pid, "unidade": "PC", "ncm": "8481.80.95", **extra}, headers=_cad())
    assert r.status_code == status and r.json()["erro"]["codigo"] == codigo, r.text


async def test_post_material_correcao_com_fonte(api):
    pid = await _item_novo_valvula(api)
    corpo = {"pedido_id": pid, "unidade": "PC", "ncm": "8481.80.95",
             "atributos": [{"atributo": "PASSAGEM", "valor": "REDUZIDA", "fonte_documento": "e-mail do solicitante 06/11"}]}
    r = await api.post("/v1/materiais", json=corpo, headers=_cad())
    assert r.status_code == 201
    ev = await linha(api.ctx.pool, "SELECT fonte_tipo, fonte_documento FROM evidencia WHERE chave = ? AND atributo = 'PASSAGEM'",
                     (r.json()["codigo"],))
    assert (ev["fonte_tipo"], ev["fonte_documento"]) == ("CADASTRISTA", "e-mail do solicitante 06/11")


async def test_item_fora_do_pdm_cadastrado_com_padrao_minimo(api):
    pid = await _pedido(api, "notebook 16gb ram para o técnico")
    await _processar(api)
    assert (await api.get(f"/v1/pedidos/{pid}", headers=_cad())).json()["fila"] == "SEM_PDM"
    sem = await api.post("/v1/materiais", json={"pedido_id": pid, "unidade": "PC", "ncm": "8471.30.12"}, headers=_cad())
    assert sem.status_code == 422
    r = await api.post("/v1/materiais", json={"pedido_id": pid, "unidade": "PC", "ncm": "8471.30.12", "pdm_pendente": True,
                                              "descricao": "notebook 16gb ram"}, headers=_cad())
    assert r.status_code == 201 and r.json()["descricao_padrao"] == "NOTEBOOK 16GB RAM"
    m = (await api.get(f"/v1/materiais/{r.json()['codigo']}", headers=_cad())).json()
    assert m["pdm_pendente"] is True
    tipos = [e["tipo"] for e in await linhas(api.ctx.pool, "SELECT tipo FROM outbox_evento WHERE chave = ? ORDER BY evento_id", (pid,))]
    assert tipos == ["pedido.aberto", "pedido.encerrado"]


async def test_resolucao_usar_codigo_e_devolver(api):
    await inserir_material(api.ctx.pool, "10293847", "VALVULA ESFERA", "PDM040")
    pid = await _item_novo_valvula(api)
    invalido = await api.post(f"/v1/pedidos/{pid}/resolucoes", json={"acao": "USAR_CODIGO", "codigo": "999", "justificativa": "x"},
                              headers=_cad())
    assert invalido.status_code == 422
    r = await api.post(f"/v1/pedidos/{pid}/resolucoes", json={"acao": "USAR_CODIGO", "codigo": "10293847", "justificativa": "mesmo item"},
                       headers=_cad())
    assert r.json()["status"] == "CONCLUIDO" and r.json()["codigo_material"] == "10293847"
    fora = await api.post(f"/v1/pedidos/{pid}/resolucoes", json={"acao": "DEVOLVER", "pergunta": "?", "justificativa": "x"},
                          headers=_cad())
    assert fora.status_code == 409


async def test_cancelar(api):
    pid = await _pedido(api, PARAFUSO_SEM_CLASSE)
    await _processar(api)
    r = await api.post(f"/v1/pedidos/{pid}/cancelar", json={"motivo": "não preciso mais"}, headers=_user("outro"))
    assert r.json()["status"] == "CANCELADO"
    assert (await api.post(f"/v1/pedidos/{pid}/cancelar", json={"motivo": "x"}, headers=_user())).status_code == 409
    assert (await linha(api.ctx.pool, "SELECT count(*) AS n FROM pedido WHERE id = ?", (pid,)))["n"] == 1
    assert (await linha(api.ctx.pool, "SELECT responsavel FROM decisao WHERE pedido_id = ? AND saida = 'CANCELADO'", (pid,)))["responsavel"] == "outro"


async def _proposta(pool, tipo, alvo, dados, exige_fiscal=False):
    from cadastro.servicos.comum import jsonb
    async with pool.connection() as conn:
        return (await (await conn.execute(
            "INSERT INTO proposta (tipo, origem, alvo, dados, status, exige_fiscal) VALUES (?, 'SANEAMENTO', ?, ?, "
            "'SUGERIDA', ?) RETURNING id", (tipo, alvo, jsonb(dados), exige_fiscal))).fetchone())["id"]


async def test_bloqueio_de_duplicata_por_put(api):
    pool = api.ctx.pool
    await inserir_material(pool, "10293847", "VALVULA ESFERA 2POL", "PDM040")
    await inserir_material(pool, "20384756", "VALV ESF 2POL", "PDM040")
    prop = await _proposta(pool, "BLOQUEIO_DUPLICATA", "20384756", {"codigo_ativo": "10293847"})
    nao_aprovada = await api.put("/v1/materiais/20384756", json={"proposta_id": prop, "versao_material": 1}, headers=_cad())
    assert nao_aprovada.status_code == 409
    assert (await api.post(f"/v1/propostas/{prop}/aprovar", json={"justificativa": "mesma válvula"}, headers=_cad())).status_code == 200
    r = await api.put("/v1/materiais/20384756", json={"proposta_id": prop, "versao_material": 1}, headers=_cad())
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["codigo_ativo"]) == ("BLOQUEADO", "10293847")
    assert (await linha(pool, "SELECT tipo FROM outbox_evento WHERE chave = '20384756'"))["tipo"] == "material.bloqueado"
    repetido = await api.put("/v1/materiais/20384756", json={"proposta_id": prop, "versao_material": 2}, headers=_cad())
    assert repetido.status_code == 409
    hist = (await api.get("/v1/propostas", params={"alvo": "20384756"}, headers=_cad())).json()["itens"][0]["historico"]
    assert [h["status_para"] for h in hist] == ["APROVADA", "APLICADA"]


async def test_put_versao_antiga_e_ncm_exige_fiscal(api):
    pool = api.ctx.pool
    await inserir_material(pool, "24019866", "PORCA SEXTAVADA M16", "PDM003", ncm="7318.15.00")
    prop = await _proposta(pool, "CORRECAO", "24019866", {"campo": "ncm", "valor": "7318.16.00"}, exige_fiscal=True)
    await api.post(f"/v1/propostas/{prop}/aprovar", json={"justificativa": "sinalizar"}, headers=_cad())
    antiga = await api.put("/v1/materiais/24019866", json={"proposta_id": prop, "versao_material": 0}, headers=_cad())
    assert antiga.status_code == 409
    fiscal = await api.put("/v1/materiais/24019866", json={"proposta_id": prop, "versao_material": 1}, headers=_cad())
    assert fiscal.status_code == 422 and fiscal.json()["erro"]["codigo"] == "EXIGE_FISCAL"


async def test_rejeitar_proposta(api):
    await inserir_material(api.ctx.pool, "1", "X", "PDM040")
    prop = await _proposta(api.ctx.pool, "CORRECAO", "1", {"campo": "unidade", "valor": "PC"})
    assert (await api.post(f"/v1/propostas/{prop}/rejeitar", json={"justificativa": "não"}, headers=_cad())).json()["status"] == "REJEITADA"
    assert (await api.post(f"/v1/propostas/{prop}/aprovar", json={"justificativa": "sim"}, headers=_cad())).status_code == 409


async def test_equivalencias(api):
    pool = api.ctx.pool
    await inserir_material(pool, "F1", "FILTRO OLEO LF691A FLEETGUARD", "PDM100")
    await inserir_material(pool, "F2", "FILTRO OLEO P550425 DONALDSON", "PDM100")
    corpo = {"codigo_a": "F1", "codigo_b": "F2", "tipo": "EQUIVALENTE_MARCA", "evidencia": {"fonte": "catalogo"}}
    r = await api.post("/v1/equivalencias", json=corpo, headers=_cad())
    assert r.status_code == 201
    assert (await api.post("/v1/equivalencias", json=corpo, headers=_cad())).status_code == 409
    vid = r.json()["id"]
    assert (await api.post(f"/v1/equivalencias/{vid}/desativar", json={"motivo": "x"}, headers=_cad())).json()["status"] == "INATIVO"
    assert (await api.post(f"/v1/equivalencias/{vid}/desativar", json={"motivo": "x"}, headers=_cad())).status_code == 409
    status = await linhas(pool, "SELECT status FROM material WHERE codigo IN ('F1', 'F2')")
    assert {s["status"] for s in status} == {"ATIVO"}  # never merged


def _servico():
    return {"X-Internal-Token": TOKEN_TESTE, "X-User-Role": "servico", "X-Service-Name": "worker-service"}


async def test_outbox_pela_api(api):
    await _item_novo_valvula(api)
    await inserir_material(api.ctx.pool, "1", "X", "PDM040")
    pid = await _pedido(api, "notebook 8gb")
    await _processar(api)
    r = await api.get("/v1/eventos", params={"status": "pendente", "limite": 10}, headers=_servico())
    assert r.status_code == 200
    eventos = r.json()["eventos"]
    assert [e["tipo"] for e in eventos] == ["pedido.aberto"] and eventos[0]["chave"] == pid
    eid = eventos[0]["evento_id"]
    assert (await api.post(f"/v1/eventos/{eid}/ack", headers=_servico())).json()["status"] == "ENTREGUE"
    assert (await api.post(f"/v1/eventos/{eid}/ack", headers=_servico())).status_code == 200  # idempotent
    assert (await api.get("/v1/eventos", headers=_servico())).json()["eventos"] == []
    assert (await api.post("/v1/eventos/999999/ack", headers=_servico())).status_code == 404


@pytest.mark.parametrize(
    "metodo, rota, hdrs, status",
    [
        ("get", "/v1/eventos", headers("cadastrista"), 403),
        ("get", "/v1/materiais/1", {"X-Internal-Token": TOKEN_TESTE, "X-User-Role": "servico", "X-Service-Name": "worker-service"}, 403),
        ("get", "/v1/propostas", {"X-Internal-Token": TOKEN_TESTE, "X-User-Role": "servico", "X-Service-Name": "worker-service"}, 403),
        ("post", "/v1/pedidos", {"X-Internal-Token": TOKEN_TESTE, "X-User-Role": "servico", "X-Service-Name": "worker-service"}, 403),
        ("get", "/v1/propostas", {"X-User-Role": "cadastrista", "X-User-Id": "camila"}, 401),
        ("post", "/v1/materiais", headers("solicitante"), 401),
        ("delete", "/v1/materiais/1", headers("cadastrista"), 405),
        ("delete", "/v1/pedidos/1", headers("cadastrista"), 405),
        ("delete", "/v1/equivalencias/1/desativar", headers("cadastrista"), 405),
    ],
    ids=["cadastrista-no-outbox", "servico-em-materiais", "servico-em-propostas", "servico-cria-pedido",
         "sem-token", "solicitante-cria-material", "delete-material", "delete-pedido", "delete-vinculo"],
)
async def test_matriz_de_acesso(api, metodo, rota, hdrs, status):
    r = await api.request(metodo.upper(), rota, headers=hdrs, json={} if metodo == "post" else None)
    assert r.status_code == status


async def test_entrada_invalida_nao_vaza_detalhe_interno(api):
    r = await api.post("/v1/pedidos", json={"canal": "FAX", "texto": ""}, headers=_user())
    assert r.status_code == 422 and r.json()["erro"]["codigo"] == "ENTRADA_INVALIDA"
    assert "Traceback" not in r.text


async def test_idempotency_key_is_scoped_to_authenticated_user(api):
    first = await _pedido(api, "licença de software", chave="shared", usuario="user-a")
    second = await _pedido(api, "licença de software", chave="shared", usuario="user-b")
    assert first != second
    assert await _pedido(api, "licença de software", chave="shared", usuario="user-a") == first

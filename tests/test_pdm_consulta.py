"""Authenticated schema/search HTTP using a fixture PDM, without DB or LLM calls."""
import httpx
import pytest
from cadastro.app import create_app
from cadastro.pdm.modelo import Pdm, ClassePdm, AtributoPdm
from cadastro.pdm.consulta import ConsultaPdm
from conftest import headers

@pytest.fixture
def consulta():
    c = ClassePdm("PDM001", "PARAFUSO", "SEXTAVADO", "FIX", "UN", "ATRIBUTOS")
    c.atributos.append(AtributoPdm("BITOLA", 1, True, "sempre", "Mxx", ("M12",)))
    return ConsultaPdm(Pdm({c.id_pdm:c}, frozenset({"UN"})))

async def test_schema_search_authorization_and_boundaries(settings, consulta):
    app = create_app(settings)
    app.state.consulta_pdm = consulta
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for path in ("/v1/pdm", "/v1/pdm/classes?q=parafuso"):
            assert (await client.get(path)).status_code == 401
        assert (await client.get("/v1/pdm", headers=headers("servico"))).status_code == 403
        schema = await client.get("/v1/pdm", headers=headers())
        assert schema.status_code == 200
        assert schema.json()["classes"][0]["atributos"][0]["obrigatorio"] is True
        result = await client.get("/v1/pdm/classes?q=parafuso", headers=headers())
        assert result.status_code == 200
        assert result.json()[0]["classe"]["id"] == "PDM001"
        assert result.json()[0]["score"] > 0
        assert (await client.get("/v1/pdm/classes?q=zzzz", headers=headers())).json() == []
        assert (await client.get("/v1/pdm/classes?q=a&limite=1000", headers=headers())).status_code == 422
        assert (await client.get("/v1/pdm/classes?q=", headers=headers())).status_code == 422
    assert consulta.index.describe()["loaded"] is False


@pytest.mark.parametrize("query", ["pa se", "pa", "para", "par sex", "PAR SEX", "paraf sex", "parafuso sextavado"])
def test_class_name_prefixes_rank_joint_match_first(query):
    classes = [ClassePdm("PDM001", "PARAFUSO", "SEXTAVADO", "FIX", "UN", "ATRIBUTOS"),
               ClassePdm("PDM005", "PORCA", "SEXTAVADA", "FIX", "UN", "ATRIBUTOS"),
               ClassePdm("PDM080", "MOTOR", "PARTIDA", "MOT", "UN", "ATRIBUTOS")]
    search = ConsultaPdm(Pdm({c.id_pdm:c for c in classes}, frozenset({"UN"})))
    result = search.buscar(query)
    assert result[0]["classe"]["id"] == "PDM001"
    assert "PARAFUSO" in result[0]["termos"]
    if len(query.split()) > 1:
        assert "SEXTAVADO" in result[0]["termos"]
    assert search.index.describe()["loaded"] is False


def test_prefix_expansion_does_not_guess_short_tokens_or_codes(consulta):
    assert consulta.buscar("p s") == []
    assert consulta.buscar("PDM00") == []
    assert consulta.buscar("PDM001")[0]["classe"]["id"] == "PDM001"


def test_search_indexes_only_noun_and_qualifier(consulta):
    assert consulta.documents == [{"id":"PDM001", "text":"PARAFUSO SEXTAVADO", "metadata":{}}]
    assert consulta.buscar("BITOLA") == []


def test_semantic_fallback_is_lazy_cached_and_keeps_original_query():
    calls = []
    class NeuralDouble:
        def search(self, query, mode, k):
            calls.append((query, mode))
            return [{"id":"PDM001", "score":0.4}]
    builds = []
    def factory(documents):
        builds.append(documents)
        return NeuralDouble()
    c = ClassePdm("PDM001", "PARAFUSO", "SEXTAVADO", "FIX", "UN", "ATRIBUTOS")
    search = ConsultaPdm(Pdm({c.id_pdm:c}, frozenset({"UN"})), factory)
    assert search.buscar("pa se")[0]["metodo"] == "textual"
    assert builds == []
    assert search.buscar("fixador")[0]["metodo"] == "semantic"
    assert search.buscar("prendedor")[0]["metodo"] == "semantic"
    assert len(builds) == 1
    assert calls == [("fixador", "semantic"), ("prendedor", "semantic")]
    assert builds[0][0]["text"] == "PARAFUSO SEXTAVADO"


async def test_semantic_failure_is_503_without_private_message(settings):
    from cadastro_rag.retrieval import BackendUnavailableError
    class FailingModel:
        def search(self, query, mode, k):
            raise BackendUnavailableError("PRIVATE_MODEL_DETAILS")
    c = ClassePdm("PDM001", "PARAFUSO", "SEXTAVADO", "FIX", "UN", "ATRIBUTOS")
    app = create_app(settings)
    app.state.consulta_pdm = ConsultaPdm(Pdm({c.id_pdm:c}, frozenset({"UN"})), lambda docs: FailingModel())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/v1/pdm/classes?q=fixador", headers=headers())
    assert response.status_code == 503
    assert response.json()["erro"]["codigo"] == "BUSCA_SEMANTICA_INDISPONIVEL"
    assert "PRIVATE_MODEL_DETAILS" not in response.text


def test_warmup_builds_only_the_configured_semantic_index(consulta):
    calls = []
    class Semantic:
        def search(self, query, mode, k):
            calls.append((query, mode, k))
            return []
    consulta._semantic_factory = lambda documents: Semantic()
    consulta.warm()
    assert calls == [("semantic warmup", "semantic", 1)]
    assert consulta._semantic_index is not None

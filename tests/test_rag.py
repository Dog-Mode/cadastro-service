from cadastro.portas.rag import RagBusca


def test_rag_tools_hybrid_ranks_owned_documents_without_claiming_identity():
    search = RagBusca(None)
    rows = [{"codigo": "1", "descricao_longa": "VALVULA ESFERA INOX 316 NPT"},
            {"codigo": "2", "descricao_longa": "PARAFUSO SEXTAVADO M12 CLASSE 8.8"}]
    result = search._search(rows, "valvula esfera inox", 2)
    assert result[0]["id"] == "1"
    assert "semantic" in result[0]["components"]
    assert result[0]["components"]["score_is_probability"] is False
    assert search._search([], "valvula", 2) == []

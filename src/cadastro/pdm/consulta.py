"""Read-only PDM projection and Rag-Tools ranking over the owning service snapshot."""
from cadastro.pdm.modelo import Pdm
from cadastro_rag.retrieval import Retriever, tokenize


def projetar(pdm: Pdm) -> dict:
    """Expose the loaded authoritative schema; never import a synthetic catalog."""
    classes = []
    for c in sorted(pdm.classes.values(), key=lambda c: c.id_pdm):
        classes.append({
            "id": c.id_pdm, "substantivo": c.substantivo or "", "qualificador": c.qualificador,
            "grupo": c.grupo_mercadoria or "", "grupoDescricao": None,
            "unidade": c.unidade_padrao or "", "unidadeDescricao": None,
            "ncm": next(iter(c.ncms)) if len(c.ncms) == 1 else None,
            "ncmOpcoes": [{"ncm": n.ncm, "regra": n.regra or ""} for n in c.ncm],
            "criterio": c.criterio_identidade or "", "porReferencia": c.por_referencia,
            "substantivos": list(c.substantivos),
            "atributos": [{"nome": a.atributo, "ordem": a.ordem, "obrigatorio": a.obrigatorio,
                "quando": a.quando_se_aplica or "", "formato": a.formato or "",
                "valores": list(a.valores_permitidos or ())} for a in c.atributos],
            "fonte": {"arquivo": "cadastro-service:PDM ativo", "aba": "pdm_classe", "linha": 0},
        })
    return {"classes": classes, "regras": []}


class ConsultaPdm:
    """Build the lexical index once per loaded PDM; no model load or API call."""
    def __init__(self, pdm: Pdm):
        self.schema = projetar(pdm)
        self.classes = {c["id"]: c for c in self.schema["classes"]}
        self.name_tokens = {
            c["id"]: set(tokenize(" ".join([c["substantivo"], c["qualificador"] or "", *c["substantivos"]])))
            for c in self.classes.values()
        }
        self.vocabulary = set().union(*self.name_tokens.values()) if self.name_tokens else set()
        self.index = Retriever([{"id": c["id"], "text": " ".join([
            c["id"], c["substantivo"], c["qualificador"] or "", *c["substantivos"],
            *[a["nome"] for a in c["atributos"]]]), "metadata": {}}
            for c in self.classes.values()], lazy=True)

    def buscar(self, texto: str, limite: int = 10) -> list[dict]:
        """Return hypotheses and raw BM25 relevance, never class confirmation."""
        termos = set(tokenize(texto))
        if not termos or not self.classes:
            return []
        # Expand only alphabetic name prefixes, never part numbers, codes or short fragments.
        alternativas = {t: {t} for t in termos}
        for t in termos:
            if t.isalpha() and len(t) >= 3 and t not in self.vocabulary:
                alternativas[t].update(word for word in self.vocabulary if word.startswith(t))
        consulta = " ".join(sorted(set().union(*alternativas.values())))
        hits = self.index.search(consulta, mode="textual", k=len(self.classes))
        resultados = []
        for hit in hits:
            if hit["score"] <= 0:
                continue
            palavras = set(tokenize(hit["text"]))
            cobertura = sum(bool(opcoes & palavras) for opcoes in alternativas.values())
            resultados.append((cobertura, {
                "classe": self.classes[hit["id"]], "score": hit["score"],
                "termos": sorted(set().union(*alternativas.values()) & palavras),
                "expansoes": {t: sorted(opcoes - {t}) for t, opcoes in alternativas.items() if len(opcoes) > 1},
            }))
        # Joint matches outrank an isolated common qualifier in another family.
        resultados.sort(key=lambda item: (-item[0], -item[1]["score"], item[1]["classe"]["id"]))
        return [item for _, item in resultados[:limite]]

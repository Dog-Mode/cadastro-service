"""Read-only PDM projection and Rag-Tools ranking over the owning service snapshot."""
from threading import Lock
import re
from cadastro.pdm.modelo import Pdm
from cadastro_rag.retrieval import BackendUnavailableError
from cadastro_rag.embeddings import EmbeddingProvider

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
    """Name-only lexical retrieval, then an explicitly configured neural fallback."""
    def __init__(self, pdm: Pdm, semantic_factory=None):
        self.schema = projetar(pdm)
        self.classes = {c["id"]: c for c in self.schema["classes"]}
        self.name_tokens = {
            c["id"]: set(tokenize(" ".join([c["substantivo"], c["qualificador"] or ""])))
            for c in self.classes.values()
        }
        self.vocabulary = set().union(*self.name_tokens.values()) if self.name_tokens else set()
        self.documents = [{"id": c["id"], "text": " ".join([
            c["substantivo"], c["qualificador"] or ""]), "metadata": {}}
            for c in self.classes.values()]
        self.index = Retriever(self.documents, lazy=True)
        self._semantic_factory = semantic_factory
        self._semantic_index = None
        self._semantic_lock = Lock()

    def _fallback(self, texto: str, limite: int) -> list[dict]:
        if self._semantic_factory is None:
            return []
        if not self._semantic_lock.acquire(timeout=10):
            raise BackendUnavailableError("Semantic search is busy; try again")
        try:
            if self._semantic_index is None:
                self._semantic_index = self._semantic_factory(self.documents)
            hits = self._semantic_index.search(texto, mode="semantic", k=limite)
            return [{"classe": self.classes[h["id"]], "score": h["score"],
                     "termos": [], "expansoes": {}, "metodo": "semantic"} for h in hits]
        finally:
            self._semantic_lock.release()

    def warm(self) -> None:
        """Load and encode the configured semantic index before accepting traffic."""
        if self._semantic_factory is not None and self.documents:
            self._fallback("semantic warmup", 1)

    def buscar(self, texto: str, limite: int = 10) -> list[dict]:
        """Return hypotheses and raw BM25 relevance, never class confirmation."""
        original = texto.strip().upper()
        if re.fullmatch(r"PDM[0-9]+", original):
            return [{"classe": self.classes[original], "score": 0.0, "termos": [original],
                     "expansoes": {}, "metodo": "id"}] if original in self.classes else []
        termos = {t for t in tokenize(texto) if len(t) >= 2}
        if not termos or not self.classes:
            return []
        # Expand name prefixes of two or more letters; numeric and punctuated identifiers stay exact.
        alternativas = {t: {t} for t in termos}
        for t in termos:
            if t.isalpha() and len(t) >= 2 and t not in self.vocabulary:
                alternativas[t].update(word for word in self.vocabulary if word.startswith(t))
        consulta = " ".join(sorted(set().union(*alternativas.values())))
        hits = self.index.search(consulta, mode="textual", k=len(self.classes))
        resultados = []
        for hit in hits:
            if hit["score"] <= 0:
                continue
            palavras = set(tokenize(hit["text"]))
            cobertura = sum(bool(opcoes & palavras) for opcoes in alternativas.values())
            if cobertura != len(termos):
                continue
            resultados.append((cobertura, {
                "metodo": "textual",
                "classe": self.classes[hit["id"]], "score": hit["score"],
                "termos": sorted(set().union(*alternativas.values()) & palavras),
                "expansoes": {t: sorted(opcoes - {t}) for t, opcoes in alternativas.items() if len(opcoes) > 1},
            }))
        # Joint matches outrank an isolated common qualifier in another family.
        resultados.sort(key=lambda item: (-item[0], -item[1]["score"], item[1]["classe"]["id"]))
        return [item for _, item in resultados[:limite]] if resultados else self._fallback(texto, limite)


def semantic_factory(model: str, revision: str, device: str = "cpu", query_prompt: str = ""):
    """Use cached, pinned local weights only; lexical queries do not load them."""
    if not model:
        return None
    def build(documents):
        provider = EmbeddingProvider(model=model, revision=revision, device=device,
            batch_size=1, local_files_only=True, embedding_dimensions=1024, precision="float32")
        return Retriever(documents, backend="sentence_transformers", provider=provider,
                         query_prefix=query_prompt, document_prefix="", lazy=True)
    return build

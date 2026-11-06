"""Question to the requester when information is missing (plan D10).

The content (which attributes, which options) always comes from this template and the PDM. An LLM
may only reword the text, and the caller falls back to this text when it fails.
"""

import logging

from cadastro.dominio.especificacao import Especificacao
from cadastro.pdm.modelo import ClassePdm
from cadastro.validacao.regras import substantivo_qualificador

logger = logging.getLogger(__name__)

_MAX_OPCOES = 10


def gerar_pergunta(spec: Especificacao, classe: ClassePdm, faltantes: list[str]) -> str:
    """Build an objective question listing the missing attributes and their allowed values.

    Args:
        spec: Structured request.
        classe: Its PDM class.
        faltantes: Decisive attributes without a value.

    Returns:
        Question in Portuguese, ending with the option of answering "não sei".
    """
    item = substantivo_qualificador(classe, spec).lower()
    linhas = [f"Para seguir com o cadastro de {item}, informe:"]
    for nome in faltantes:
        definicao = classe.atributo(nome)
        if definicao and definicao.valores_permitidos:
            opcoes = ", ".join(definicao.valores_permitidos[:_MAX_OPCOES])
            extra = ", ..." if len(definicao.valores_permitidos) > _MAX_OPCOES else ""
            linhas.append(f"- {nome} (opções: {opcoes}{extra})")
        elif definicao and definicao.formato:
            linhas.append(f"- {nome} (formato: {definicao.formato})")
        else:
            linhas.append(f"- {nome}")
    linhas.append("Se não souber, responda \"não sei\" e o pedido segue para a cadastrista.")
    return "\n".join(linhas)


_SISTEMA_REESCRITA = (
    "Reescreva a pergunta abaixo para um técnico de manutenção, em português simples e cordial, "
    "mantendo todos os nomes de atributos e todas as opções exatamente como estão. Não acrescente "
    "atributos, opções ou exigências. Responda só com a pergunta reescrita."
)


async def reescrever(llm, modelo: str | None, pergunta: str, faltantes: list[str]) -> str:
    """Optionally reword the template question with the LLM (plan D10).

    Args:
        llm: LLM client.
        modelo: ``CADASTRO_LLM_MODEL_PERGUNTA``; empty keeps the template.
        pergunta: Template question.
        faltantes: Attributes the question must still name.

    Returns:
        The reworded text when it still names every missing attribute; otherwise the template.
    """
    if not modelo:
        return pergunta
    texto = await llm.texto(etapa="pergunta", modelo=modelo, sistema=_SISTEMA_REESCRITA, mensagem=pergunta)
    if not texto or any(nome not in texto for nome in faltantes):
        logger.info("Question rewording discarded; keeping the template")
        return pergunta
    return texto

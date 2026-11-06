"""Question to the requester when information is missing (plan D10).

The content (which attributes, which options) always comes from this template and the PDM. An LLM
may only reword the text, and the caller falls back to this text when it fails.
"""

from cadastro.dominio.especificacao import Especificacao
from cadastro.pdm.modelo import ClassePdm
from cadastro.validacao.regras import substantivo_qualificador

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

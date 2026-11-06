"""Fake LLM client for tests and offline runs: answers come from a function, nothing leaves the process."""

import logging
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

Resposta = Callable[[str, str, dict[str, Any] | None], Any]


class ClienteLLMFalso:
    """:class:`ClienteLLM` whose answers are produced by ``responder(etapa, mensagem, schema)``."""

    def __init__(self, responder: Resposta | None = None) -> None:
        """Create the fake.

        Args:
            responder: Returns the JSON dict (or text) for a call, or None to simulate a failure.
                Without it every call fails.
        """
        self._responder = responder or (lambda _e, _m, _s: None)
        self.chamadas: list[tuple[str, str]] = []

    async def json_estruturado(self, *, etapa: str, modelo: str, sistema: str, mensagem: str,
                               schema: dict[str, Any], esforco: str = "medium",
                               max_tokens: int = 4096) -> dict[str, Any] | None:
        """Record the call and return the scripted JSON."""
        self.chamadas.append((etapa, mensagem))
        return self._responder(etapa, mensagem, schema)

    async def texto(self, *, etapa: str, modelo: str, sistema: str, mensagem: str,
                    max_tokens: int = 1024) -> str | None:
        """Record the call and return the scripted text."""
        self.chamadas.append((etapa, mensagem))
        return self._responder(etapa, mensagem, None)

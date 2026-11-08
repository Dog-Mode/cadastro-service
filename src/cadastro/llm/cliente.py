"""LLM client of this service (plan D4): the pipeline never imports the provider SDK directly.

Model ids come from the settings, one per stage, so a stage can change model without touching the
pipeline. Every call degrades: on API errors, refusals or truncated output it returns None and the
caller routes the request to a human instead of guessing.
"""

import json
import logging
from contextvars import ContextVar
from typing import Any, Protocol

import anthropic

logger = logging.getLogger(__name__)

# Opt into server-side refusal fallbacks (Anthropic's recommended routing per refusal category).
_BETA_FALLBACK = "server-side-fallback-2026-07-01"


class LimiteChamadasExcedido(RuntimeError):
    """Raised when a client built with a call budget (tests, demos) runs out of calls."""


class ClienteLLM(Protocol):
    """What the pipeline needs from a language model."""

    async def json_estruturado(
        self,
        *,
        etapa: str,
        modelo: str,
        sistema: str,
        mensagem: str,
        schema: dict[str, Any],
        esforco: str = "medium",
        max_tokens: int = 4096,
    ) -> dict[str, Any] | None:
        """Answer constrained to ``schema`` (JSON outputs), or None when no valid answer came back."""
        ...

    async def texto(
        self, *, etapa: str, modelo: str, sistema: str, mensagem: str, max_tokens: int = 1024
    ) -> str | None:
        """Free-text answer, or None on failure."""
        ...


class ClienteAnthropic:
    """:class:`ClienteLLM` over the Anthropic Messages API."""

    def __init__(self, api_key: str, timeout_s: float, limite_chamadas: int | None = None,
                 max_retries: int = 2) -> None:
        """Create the client (one per process).

        Args:
            api_key: ``ANTHROPIC_API_KEY``.
            timeout_s: Per-request timeout; the SDK retries 429/5xx/connection errors twice.
            limite_chamadas: Optional hard budget of calls for this client (end-to-end tests).
            max_retries: SDK retries; zero for a strictly bounded paid smoke.
        """
        self._cliente = anthropic.AsyncAnthropic(api_key=api_key, timeout=timeout_s, max_retries=max_retries)
        self._limite = limite_chamadas
        self.chamadas = 0
        self._ultima_chamada = ContextVar(f'claude_usage_{id(self)}', default=None)

    def metricas_ultima_chamada(self) -> dict | None:
        """Actual provider usage for the current task; never shared across concurrent requests."""
        value = self._ultima_chamada.get()
        return dict(value) if value else None

    async def fechar(self) -> None:
        """Close the provider transport owned by this adapter."""
        await self._cliente.close()

    def _contar(self, etapa: str) -> None:
        if self._limite is not None and self.chamadas >= self._limite:
            logger.error("LLM call budget exhausted (%d) at stage %s", self._limite, etapa)
            raise LimiteChamadasExcedido(etapa)
        self.chamadas += 1

    async def _criar(self, etapa: str, **kwargs: Any) -> Any | None:
        self._ultima_chamada.set({'uso': None, 'motivo_fim': None, 'request_id': None})
        self._contar(etapa)
        try:
            resposta = await self._cliente.beta.messages.create(
                betas=[_BETA_FALLBACK], fallbacks="default", **kwargs
            )
        except anthropic.RateLimitError as e:
            self._ultima_chamada.set({'uso': None, 'erro': 'RATE_LIMIT', 'motivo_fim': None})
            logger.error("LLM rate limited at stage %s: %s", etapa, e.status_code)
            return None
        except anthropic.APIStatusError as e:
            self._ultima_chamada.set({'uso': None, 'erro': 'API_STATUS', 'status_code': e.status_code})
            logger.error("LLM API error at stage %s: %s", etapa, e.status_code)
            return None
        except anthropic.APIConnectionError as e:
            self._ultima_chamada.set({'uso': None, 'erro': 'CONNECTION_ERROR'})
            logger.error("LLM unreachable at stage %s: %s", etapa, type(e).__name__)
            return None
        usage = getattr(resposta, 'usage', None)
        self._ultima_chamada.set({'uso': {
            name: getattr(usage, name, None) for name in ('input_tokens', 'output_tokens',
                'cache_creation_input_tokens', 'cache_read_input_tokens')
        } if usage else None, 'motivo_fim': resposta.stop_reason,
            'request_id': getattr(resposta, '_request_id', None) or getattr(resposta, 'id', None)})
        if resposta.stop_reason == "refusal":
            categoria = getattr(resposta.stop_details, "category", None)
            logger.warning("LLM refused at stage %s (category %s)", etapa, categoria)
            return None
        if resposta.stop_reason == "max_tokens":
            logger.warning("LLM output truncated at stage %s", etapa)
            return None
        return resposta

    async def json_estruturado(
        self,
        *,
        etapa: str,
        modelo: str,
        sistema: str,
        mensagem: str,
        schema: dict[str, Any],
        esforco: str = "medium",
        max_tokens: int = 4096,
    ) -> dict[str, Any] | None:
        """JSON answer constrained by ``output_config.format`` (structured outputs)."""
        resposta = await self._criar(
            etapa,
            model=modelo,
            max_tokens=max_tokens,
            system=sistema,
            messages=[{"role": "user", "content": mensagem}],
            output_config={"effort": esforco, "format": {"type": "json_schema", "schema": schema}},
        )
        if resposta is None:
            return None
        texto = next((b.text for b in resposta.content if b.type == "text"), None)
        try:
            return json.loads(texto) if texto else None
        except json.JSONDecodeError as e:
            self._ultima_chamada.set({**(self._ultima_chamada.get() or {}), 'erro': 'JSON_INVALIDO'})
            logger.error("LLM returned invalid JSON at stage %s: %s", etapa, e)
            return None

    async def texto(
        self, *, etapa: str, modelo: str, sistema: str, mensagem: str, max_tokens: int = 1024
    ) -> str | None:
        """Free text (used only to reword the question to the requester)."""
        resposta = await self._criar(
            etapa,
            model=modelo,
            max_tokens=max_tokens,
            system=sistema,
            messages=[{"role": "user", "content": mensagem}],
            output_config={"effort": "low"},
        )
        if resposta is None:
            return None
        return "".join(b.text for b in resposta.content if b.type == "text").strip() or None

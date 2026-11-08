"""Service settings, read only from environment variables.

Every variable is documented in `.env.example`. Required variables have no default: the service
refuses to start without them and says which ones to configure.
"""

import logging

from typing import Literal

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)


class ConfiguracaoInvalida(RuntimeError):
    """Raised when a required environment variable is missing or empty."""


class Settings(BaseSettings):
    """Runtime configuration of the cadastro-service."""

    # No env_file: the process reads only its environment (Compose or the shell provides it), so a
    # stray .env never changes behaviour and tests never pick up a real key by accident.
    model_config = SettingsConfigDict(env_file=None, extra="ignore", case_sensitive=False)

    anthropic_api_key: SecretStr
    internal_service_token: SecretStr
    cadastro_database_url: SecretStr = SecretStr("")
    cadastro_estado_uri: str = ""
    cadastro_llm_model_classifica: str
    cadastro_llm_model_extrai: str
    cadastro_llm_model_pergunta: str = ""
    cadastro_llm_timeout_s: float = 60.0
    cadastro_pdm_semantic_model: str = ""
    cadastro_pdm_semantic_revision: str = ""
    cadastro_pdm_semantic_device: str = "cpu"
    cadastro_pdm_semantic_query_prompt: str = ""
    busca_service_url: str = ""
    busca_timeout_s: float = 5.0
    enriquece_timeout_s: float = 30.0
    cadastro_busca_backend: Literal['lsa', 'neural'] = 'lsa'
    cadastro_busca_s3_vigente: str = ''
    cadastro_busca_s3_novos: str = ''
    cadastro_llm_model_enriquece: str = ''
    cadastro_enriquece_fontes_path: str = ''
    cadastro_enriquece_max_passos: int = Field(default=6, ge=1, le=8)
    cadastro_enriquece_auditoria: str = 'logs/enriquecimento'
    allowlist_dominios_path: str = ""
    fora_do_pdm_limiar_n: int = 3
    cadastro_candidatos_extrair_max: int = 3
    cadastro_worker_ativo: bool = True
    cadastro_worker_intervalo_s: float = 1.0
    cadastro_bind_addr: str = "0.0.0.0:8000"
    log_level: str = "INFO"

    @field_validator(
        "anthropic_api_key",
        "internal_service_token",
        "cadastro_llm_model_classifica",
        "cadastro_llm_model_extrai",
        "cadastro_enriquece_auditoria",
    )
    @classmethod
    def _nao_vazio(cls, value: SecretStr | str) -> SecretStr | str:
        bruto = value.get_secret_value() if isinstance(value, SecretStr) else value
        if not bruto.strip():
            raise ValueError("variável vazia")
        return value

    @model_validator(mode="after")
    def _persistencia(self):
        if bool(self.cadastro_estado_uri.strip()) == bool(self.cadastro_database_url.get_secret_value().strip()):
            raise ValueError("Configure apenas CADASTRO_ESTADO_URI ou CADASTRO_DATABASE_URL")
        return self


def carregar_settings() -> Settings:
    """Load the settings from the environment.

    Returns:
        The validated settings.

    Raises:
        ConfiguracaoInvalida: A required variable is missing or empty. The message names the
            variables only, never their values.
    """
    try:
        return Settings()
    except ValidationError as e:
        nomes = sorted({name for err in e.errors() for name in
                        ([str(err["loc"][0]).upper()] if err["loc"] else
                         ["CADASTRO_ESTADO_URI", "CADASTRO_DATABASE_URL"])})
        logger.error("Invalid configuration: %s", ", ".join(nomes))
        # `from None` keeps the validation error (which carries the input) out of tracebacks.
        raise ConfiguracaoInvalida(
            "Configure as variáveis obrigatórias: " + ", ".join(nomes) + " (veja .env.example)"
        ) from None


def separar_bind(endereco: str) -> tuple[str, int]:
    """Split ``host:port`` (IPv6 in brackets) into host and port.

    Args:
        endereco: Value of ``CADASTRO_BIND_ADDR``.

    Returns:
        ``(host, port)``.

    Raises:
        ConfiguracaoInvalida: The address has no valid port.
    """
    host, _, porta = endereco.rpartition(":")
    if not host or not porta.isdigit() or not 0 < int(porta) < 65536:
        raise ConfiguracaoInvalida(f"CADASTRO_BIND_ADDR inválido: {endereco!r} (use host:porta)")
    return host.strip("[]"), int(porta)

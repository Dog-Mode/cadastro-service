"""Startup configuration: refuses to start without the required variables."""

import pytest

from cadastro.settings import ConfiguracaoInvalida, carregar_settings, separar_bind


@pytest.mark.parametrize(
    "ambiente, faltando",
    [
        pytest.param({}, ["ANTHROPIC_API_KEY", "INTERNAL_SERVICE_TOKEN"], id="nada-configurado"),
        pytest.param({"INTERNAL_SERVICE_TOKEN": "segredo-token-xyz"}, ["ANTHROPIC_API_KEY"], id="sem-chave"),
        pytest.param({"ANTHROPIC_API_KEY": "segredo-chave-xyz"}, ["INTERNAL_SERVICE_TOKEN"], id="sem-token"),
        pytest.param(
            {"ANTHROPIC_API_KEY": "  ", "INTERNAL_SERVICE_TOKEN": "segredo-token-xyz"},
            ["ANTHROPIC_API_KEY"],
            id="chave-vazia",
        ),
    ],
)
def test_recusa_subir_sem_obrigatorias(monkeypatch, ambiente, faltando):
    for nome in ("ANTHROPIC_API_KEY", "INTERNAL_SERVICE_TOKEN"):
        monkeypatch.delenv(nome, raising=False)
    monkeypatch.setenv("CADASTRO_DATABASE_URL", "postgresql://x")
    monkeypatch.setenv("CADASTRO_LLM_MODEL_CLASSIFICA", "m")
    monkeypatch.setenv("CADASTRO_LLM_MODEL_EXTRAI", "m")
    for nome, valor in ambiente.items():
        monkeypatch.setenv(nome, valor)
    with pytest.raises(ConfiguracaoInvalida) as erro:
        carregar_settings()
    mensagem = str(erro.value)
    for nome in faltando:
        assert nome in mensagem
    assert ".env.example" in mensagem
    assert "segredo" not in mensagem


def test_sobe_com_obrigatorias(monkeypatch):
    monkeypatch.setenv("CADASTRO_DATABASE_URL", "postgresql://x")
    monkeypatch.setenv("CADASTRO_LLM_MODEL_CLASSIFICA", "m")
    monkeypatch.setenv("CADASTRO_LLM_MODEL_EXTRAI", "m")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "t")
    assert carregar_settings().internal_service_token.get_secret_value() == "t"


@pytest.mark.parametrize(
    "valor, esperado",
    [
        pytest.param("0.0.0.0:8000", ("0.0.0.0", 8000), id="ipv4"),
        pytest.param("[::]:9000", ("::", 9000), id="ipv6"),
    ],
)
def test_separar_bind(valor, esperado):
    assert separar_bind(valor) == esperado


@pytest.mark.parametrize("valor", ["8000", "host:", "host:abc", "host:70000"])
def test_separar_bind_invalido(valor):
    with pytest.raises(ConfiguracaoInvalida):
        separar_bind(valor)


def test_recusa_sem_banco(monkeypatch):
    monkeypatch.setenv("CADASTRO_LLM_MODEL_CLASSIFICA", "m")
    monkeypatch.setenv("CADASTRO_LLM_MODEL_EXTRAI", "m")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "t")
    monkeypatch.delenv("CADASTRO_DATABASE_URL", raising=False)
    with pytest.raises(ConfiguracaoInvalida, match="CADASTRO_DATABASE_URL"):
        carregar_settings()


def test_recusa_sem_modelo_por_etapa(monkeypatch):
    for nome, valor in {"ANTHROPIC_API_KEY": "k", "INTERNAL_SERVICE_TOKEN": "t", "CADASTRO_DATABASE_URL": "postgresql://x",
                        "CADASTRO_LLM_MODEL_CLASSIFICA": "m"}.items():
        monkeypatch.setenv(nome, valor)
    monkeypatch.delenv("CADASTRO_LLM_MODEL_EXTRAI", raising=False)
    with pytest.raises(ConfiguracaoInvalida, match="CADASTRO_LLM_MODEL_EXTRAI"):
        carregar_settings()

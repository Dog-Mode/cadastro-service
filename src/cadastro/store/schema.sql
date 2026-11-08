-- Initial model of the cadastro schema (plan section 7). Nothing here is ever deleted by the API:
-- master data changes status instead.

-- PDM, imported once from the ETL seed; read-only for the service.
CREATE TABLE pdm_classe (
    id_pdm text PRIMARY KEY,
    substantivo text,
    qualificador text,
    grupo_mercadoria text,
    unidade_padrao text,
    ncm text,
    criterio_identidade text
);
CREATE TABLE pdm_atributo (
    id_pdm text NOT NULL REFERENCES pdm_classe (id_pdm),
    ordem integer NOT NULL,
    atributo text NOT NULL,
    obrigatorio boolean NOT NULL,
    quando_se_aplica text,
    formato text,
    valores_permitidos json,
    PRIMARY KEY (id_pdm, atributo)
);
CREATE TABLE pdm_ncm (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    id_pdm text NOT NULL REFERENCES pdm_classe (id_pdm),
    ncm text NOT NULL,
    regra text
);
CREATE TABLE pdm_unidade (unidade text PRIMARY KEY, descricao text);
CREATE TABLE pdm_grupo (grupo_mercadoria text PRIMARY KEY, descricao text);
CREATE TABLE pdm_substantivo (
    id_pdm text NOT NULL REFERENCES pdm_classe (id_pdm),
    substantivo_qualificador text NOT NULL,
    PRIMARY KEY (id_pdm, substantivo_qualificador)
);
CREATE TABLE pdm_regra (ordem integer PRIMARY KEY, regra text NOT NULL);

-- Master data.
CREATE TABLE material (
    codigo text PRIMARY KEY,
    descricao_longa text,
    descricao_longa_original text,
    descricao_curta text,
    texto_busca text,
    unidade text,
    ncm text,
    grupo_mercadoria text,
    fabricante text,
    referencia_fabricante text,
    centro text,
    status text NOT NULL CHECK (status IN ('ATIVO', 'BLOQUEADO', 'OBSOLETO')),
    substituto_indicado text,
    codigo_ativo text REFERENCES material (codigo) DEFERRABLE INITIALLY DEFERRED,
    id_pdm text,
    classe_regra text,
    pdm_pendente boolean NOT NULL DEFAULT false,
    origem text NOT NULL CHECK (origem IN ('BASE_LEGADA', 'CADASTRO')),
    registro_real boolean NOT NULL DEFAULT false,
    versao integer NOT NULL DEFAULT 1,
    criado_em timestamptz NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    atualizado_em timestamptz NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
);
CREATE INDEX material_id_pdm_idx ON material (id_pdm);
CREATE INDEX material_referencia_idx ON material (referencia_fabricante);
-- New codes start far above the legacy range so they never collide with imported ones.
CREATE TABLE sequence (name text PRIMARY KEY, value integer NOT NULL);
INSERT INTO sequence VALUES ('material_codigo_seq', 90000000);

CREATE TABLE material_atributo (
    codigo text NOT NULL REFERENCES material (codigo),
    atributo text NOT NULL,
    valor_original text,
    valor_normalizado text,
    estado text NOT NULL CHECK (estado IN (
        'confirmado', 'nao_informado', 'nao_encontrado', 'nao_se_aplica', 'conflitante',
        'proposto_aguardando_validacao')),
    modo text,
    PRIMARY KEY (codigo, atributo)
);

CREATE TABLE evidencia (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entidade text NOT NULL CHECK (entidade IN ('MATERIAL', 'PEDIDO')),
    chave text NOT NULL,
    atributo text NOT NULL,
    valor text,
    valor_original text,
    fonte_tipo text NOT NULL,
    fonte_documento text NOT NULL,
    fonte_dominio text,
    variante_descrita text,
    localizacao text,
    versao_data text,
    metodo text NOT NULL,
    status text NOT NULL CHECK (status IN ('PROPOSTO', 'CONFIRMADO', 'REJEITADO')),
    aprovador text,
    aprovado_em timestamptz,
    criado_em timestamptz NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
);
CREATE INDEX evidencia_chave_idx ON evidencia (entidade, chave);

-- Requests: the table is also the work queue (plan D13).
INSERT INTO sequence VALUES ('pedido_numero_seq', 0);
CREATE TABLE item_fora_pdm (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    familia text NOT NULL,
    texto_referencia text NOT NULL,
    criado_em timestamptz NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
);
CREATE TABLE pedido (
    id text PRIMARY KEY,
    origem text NOT NULL CHECK (origem IN ('API', 'CARGA_INICIAL')),
    canal text NOT NULL CHECK (canal IN ('PORTAL', 'EMAIL', 'PLANILHA')),
    texto_original text NOT NULL,
    anexo_tipo text,
    anexo_conteudo text,
    centro text,
    urgencia text,
    solicitante_id text,
    status text NOT NULL CHECK (status IN (
        'IMPORTADO', 'RECEBIDO', 'EM_PROCESSAMENTO', 'AGUARDANDO_SOLICITANTE',
        'NA_FILA_CADASTRISTA', 'CONCLUIDO', 'DEVOLVIDO', 'CANCELADO')),
    fila text,
    caminho text,
    id_pdm text,
    saida text,
    codigo_material text REFERENCES material (codigo),
    item_fora_pdm_id bigint REFERENCES item_fora_pdm (id),
    rodada integer NOT NULL DEFAULT 1,
    idempotency_key text UNIQUE,
    idempotency_hash text,
    bloqueado_ate timestamptz,
    versao integer NOT NULL DEFAULT 1,
    criado_em timestamptz NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    atualizado_em timestamptz NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
);
CREATE INDEX pedido_fila_idx ON pedido (status, criado_em);
CREATE TABLE pedido_anexo_campo (
    pedido_id text NOT NULL REFERENCES pedido (id),
    ordem integer NOT NULL,
    chave_original text,
    chave text,
    valor_original text,
    valor text,
    PRIMARY KEY (pedido_id, ordem)
);
CREATE TABLE pedido_resposta (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pedido_id text NOT NULL REFERENCES pedido (id),
    rodada integer NOT NULL,
    resposta text,
    nao_sei boolean NOT NULL DEFAULT false,
    atributo text,
    autor text NOT NULL,
    criado_em timestamptz NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
);
CREATE TABLE execucao_etapa (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pedido_id text NOT NULL REFERENCES pedido (id),
    rodada integer NOT NULL,
    etapa text NOT NULL,
    tentativa integer NOT NULL,
    status text NOT NULL CHECK (status IN ('OK', 'FALHA', 'PULADA')),
    saida json,
    erro_codigo text,
    duracao_ms integer,
    traceparent text,
    criado_em timestamptz NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
);
CREATE INDEX execucao_etapa_pedido_idx ON execucao_etapa (pedido_id, rodada);
CREATE TABLE classificacao (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entidade text NOT NULL CHECK (entidade IN ('MATERIAL', 'PEDIDO')),
    chave text NOT NULL,
    resultado text,
    camada text NOT NULL CHECK (camada IN ('heuristica', 'llm')),
    regra text,
    candidatos json,
    modelo text,
    criado_em timestamptz NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
);
CREATE TABLE decisao (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pedido_id text NOT NULL REFERENCES pedido (id),
    rodada integer NOT NULL,
    saida text NOT NULL,
    especificacao json,
    comparacoes json,
    validacao json,
    pergunta text,
    responsavel text NOT NULL,
    criado_em timestamptz NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
);

-- Proposals (saneamento and cadastro) and their history.
CREATE TABLE lote_saneamento (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    escopo json NOT NULL,
    status text NOT NULL CHECK (status IN ('PENDENTE', 'EM_PROCESSAMENTO', 'CONCLUIDO', 'FALHA')),
    total integer NOT NULL DEFAULT 0,
    processados integer NOT NULL DEFAULT 0,
    contagens json NOT NULL DEFAULT '{}',
    solicitante text NOT NULL,
    bloqueado_ate timestamptz,
    criado_em timestamptz NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    atualizado_em timestamptz NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
);
CREATE TABLE proposta (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tipo text NOT NULL CHECK (tipo IN (
        'BLOQUEIO_DUPLICATA', 'CORRECAO', 'ENRIQUECIMENTO', 'CLASSE_NOVA_PDM')),
    origem text NOT NULL CHECK (origem IN ('CADASTRO', 'SANEAMENTO')),
    alvo text NOT NULL,
    lote_id bigint REFERENCES lote_saneamento (id),
    dados json NOT NULL,
    evidencias json NOT NULL DEFAULT '[]',
    exige_fiscal boolean NOT NULL DEFAULT false,
    status text NOT NULL CHECK (status IN ('SUGERIDA', 'APROVADA', 'REJEITADA', 'APLICADA')),
    versao_material integer,
    revisor text,
    justificativa text,
    criado_em timestamptz NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    atualizado_em timestamptz NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
);
CREATE TABLE proposta_historico (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposta_id bigint NOT NULL REFERENCES proposta (id),
    status_de text,
    status_para text NOT NULL,
    autor text NOT NULL,
    justificativa text,
    criado_em timestamptz NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
);
CREATE TABLE vinculo_material (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    codigo_a text NOT NULL REFERENCES material (codigo),
    codigo_b text NOT NULL REFERENCES material (codigo),
    tipo text NOT NULL CHECK (tipo IN ('EQUIVALENTE_MARCA', 'SUBSTITUICAO_APROVADA')),
    condicoes text,
    evidencia json NOT NULL DEFAULT '{}',
    status text NOT NULL CHECK (status IN ('ATIVO', 'INATIVO')),
    autor text NOT NULL,
    motivo_desativacao text,
    criado_em timestamptz NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    atualizado_em timestamptz NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    CHECK (codigo_a <> codigo_b)
);

-- Official NCM table (plan D8, D15).
CREATE TABLE ncm_oficial (
    codigo text PRIMARY KEY,
    descricao text,
    inicio_vigencia date,
    fim_vigencia date,
    arquivo_origem text NOT NULL,
    data_download date,
    carregado_em timestamptz NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
);

-- Outbox read by the busca-service through the API (plan D7, D14).
CREATE TABLE outbox_evento (
    evento_id INTEGER PRIMARY KEY AUTOINCREMENT,
    tipo text NOT NULL CHECK (tipo IN (
        'material.criado', 'material.atualizado', 'material.bloqueado',
        'pedido.aberto', 'pedido.encerrado')),
    chave text NOT NULL,
    versao integer NOT NULL,
    dados json NOT NULL,
    status text NOT NULL DEFAULT 'PENDENTE' CHECK (status IN ('PENDENTE', 'ENTREGUE')),
    tentativas integer NOT NULL DEFAULT 0,
    criado_em timestamptz NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    entregue_em timestamptz
);
CREATE INDEX outbox_pendente_idx ON outbox_evento (evento_id) WHERE status = 'PENDENTE';

-- Seed history kept for provenance.
CREATE TABLE transformacao (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entidade text NOT NULL,
    chave text NOT NULL,
    campo text NOT NULL,
    valor_original text,
    valor_normalizado text,
    regra text NOT NULL
);
CREATE TABLE flag (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entidade text NOT NULL,
    chave text NOT NULL,
    tipo text NOT NULL,
    severidade text NOT NULL,
    detalhe text
);

# Matheus: deploy da busca PDM pelo backend, sem mock

Data: 08/11/2026.

## Escopo desta entrega

Subir a busca de classes PDM que j? funciona localmente pelo frontend em modo API.
N?o incluir enriquecimento nesta entrega.

**Vamos precisar de PostgreSQL para o cadastro-service.** A implementa??o atual l? o PDM
nas tabelas `pdm_*` desse banco. Colocar as planilhas no S3 n?o substitui essa depend?ncia.
Para reproduzir o ambiente local, podemos subir o PostgreSQL em Docker, com volume persistente.

Fluxo:

```text
Frontend em modo API ? gateway ? cadastro-service ? PostgreSQL
                                    ?
                        Rag-Tools: BM25 + BGE-M3
```

## O que j? est? funcionando localmente

- PostgreSQL em Docker, saud?vel e sem porta p?blica.
- Cadastro-service em Docker, conectado ao PostgreSQL.
- Base carregada com 44 classes PDM, 229 atributos e 23.554 materiais.
- Frontend em modo API: os resultados de classes v?m do backend, n?o dos JSONs de mock.
- Busca por ID e textual com BM25; fallback sem?ntico com BGE-M3 quando n?o h? resultado textual.
- Modelo BGE-M3 em CPU, com embeddings de 1.024 dimens?es.

Consultas realizadas pelo proxy HTTP do frontend:

| Consulta | Retorno | M?todo |
|---|---|---|
| `parafuso` | PDM001 e PDM002 | textual |
| `peca para reduzir atrito em eixo giratorio` | PDM020, PDM021 e PDM022 | semantic |

**O ?ndice vetorial ? das classes PDM e fica em mem?ria no backend.** N?o precisamos de um
banco vetorial separado para reproduzir essa busca. O PostgreSQL guarda os dados fonte;
n?o foi criado um ?ndice vetorial dos 23.554 materiais. A busca de duplicidade de materiais
n?o faz parte deste repasse.

## O que Matheus precisa provisionar

### 1. PostgreSQL com persist?ncia

O `compose.yaml` do DogMode j? possui o servi?o `postgres`, usando
`pgvector/pgvector:0.8.0-pg17`, com volume `postgres-data` e inicializa??o de schema/usu?rio
em `infra/postgres/init/01-schemas.sh`. A extens?o vetorial dessa imagem n?o ? utilizada
pela busca PDM atual.

Configurar as senhas exigidas pelo Compose:

```env
POSTGRES_PASSWORD=<secret>
CADASTRO_DB_PASSWORD=<secret>
BUSCA_DB_PASSWORD=<secret>
INTERNAL_SERVICE_TOKEN=<secret compartilhado pelo gateway e cadastro>
```

O cadastro recebe `CADASTRO_DATABASE_URL`. No Compose, ela j? aponta para o servi?o
`postgres`, banco `dogmode`, usu?rio `cadastro_app`. Manter banco e cadastro na rede interna
com volume persistente; n?o depender do disco ef?mero de uma task para guardar o banco.

### 2. Carga inicial do PDM

O ETL transforma as planilhas oficiais em `materiais.sqlite`. Esse arquivo ? s? a entrada
do importador; o backend usa PostgreSQL em runtime.

Com o arquivo dispon?vel no container ou job:

```bash
/app/.venv/bin/cadastro-importar --sqlite /seed/materiais.sqlite
```

Esse importador carrega PDM, materiais, pedidos e hist?rico juntos, uma ?nica vez.
Depois, reiniciar o cadastro-service para recarregar o PDM. N?o repetir a carga sobre
um banco j? populado nem apagar dados para refaz?-la.

### 3. Imagem do cadastro com suporte sem?ntico e pesos do modelo

- Incluir PyTorch CPU e Sentence Transformers no build, com vers?es fixadas.
- O Dockerfile atual tem o argumento `PDM_SEMANTIC_EXTRA=1` para instalar o extra `semantic`.
  Conferir a distribui??o de PyTorch para manter o runtime CPU.
- Disponibilizar os pesos BGE-M3 em `/models/bge-m3`, por imagem ou armazenamento montado.
  Os arquivos usados localmente ocupam aproximadamente 2,3 GB.
- Revis?o do modelo usada: `5617a9f61b028005a4858fdac845db406aefb181`.
- O modelo ? carregado de arquivos locais; n?o depende de download durante a consulta.
- Aquecer o ?ndice antes de liberar a busca. Cada processo reconstr?i o ?ndice ap?s reiniciar.
- Dimensionar CPU e mem?ria para carregar o modelo; o tamanho da task do gateway n?o serve
  automaticamente como refer?ncia para esse servi?o.

```env
CADASTRO_PDM_SEMANTIC_MODEL=/models/bge-m3
CADASTRO_PDM_SEMANTIC_DEVICE=cpu
OMP_NUM_THREADS=4
MKL_NUM_THREADS=4
```

A busca PDM n?o chama Claude. Entretanto, o startup atual do cadastro-service ainda exige
`ANTHROPIC_API_KEY` por compartilhar o runtime com o pipeline de cadastro; fornecer pelo
mecanismo de secrets. N?o colocar a chave no frontend ou na imagem.

### 4. Frontend e gateway

```env
# Frontend
FRONTEND_DATA_MODE=api
GATEWAY_URL=http://gateway:8080

# Gateway
CADASTRO_SERVICE_URL=http://cadastro:8000
```

Os endere?os acima valem para a rede Compose. No deploy remoto, usar os endere?os internos
correspondentes. Gateway e cadastro devem receber o mesmo `INTERNAL_SERVICE_TOKEN`.

As rotas usadas s?o `GET /v1/pdm` e `GET /v1/pdm/classes?q=...`, encaminhadas pelo proxy do
frontend em `/api/gw/v1/...`. Falhas n?o devem retornar dados mock silenciosamente.

O teste local usa um proxy tempor?rio sem login, limitado a `127.0.0.1:8080`, com identidade
`teste-local`. Ele n?o ? o gateway de produ??o. Para o deploy, conectar o gateway e o login
Cognito adotados pelo time. A `main` local n?o possui o fluxo completo de login no navegador;
a integra??o anterior est? preservada na `feat/integracao_deploy`. Integrar apenas o necess?rio
para autenticar esta busca, sem trazer enriquecimento para o escopo.

## Docker local j? ligado

| Container | Papel |
|---|---|
| `dogmode-main-local-postgres-1` | PostgreSQL com a carga real e volume persistente |
| `dogmode-main-local-cadastro-1` | Backend com busca PDM e BGE-M3 |
| `dogmode-local-no-login` | Proxy tempor?rio exclusivo para teste local |

O frontend est? em `http://127.0.0.1:3000/cadastro`, executado localmente com Next.js.
A imagem sem?ntica local se chama `dogmode-local-semantic:latest`.

**A imagem sem?ntica e a montagem do modelo foram preparadas localmente, com configura??o
tempor?ria. Ainda precisam virar build/configura??o versionados e imagens publicadas no ECR.**
O Compose padr?o sozinho n?o reproduz a montagem dos pesos.

Para iniciar os servi?os base a partir do Compose, depois de configurar o `.env`:

```bash
docker compose up -d --build postgres cadastro gateway
```

Esse comando inicia os servi?os base. A carga inicial e a configura??o/montagem sem?ntica
acima continuam necess?rias; n?o confundir container iniciado com busca pronta.

## Ordem da entrega

1. Provisionar PostgreSQL persistente e configurar credenciais/conex?o.
2. Versionar o build CPU e a disponibiliza??o do BGE-M3; publicar a imagem do cadastro.
3. Subir o backend e importar o PDM/base uma ?nica vez.
4. Aquecer o modelo e confirmar as 44 classes carregadas.
5. Conectar gateway e frontend em modo API com a autentica??o do ambiente remoto.
6. Repetir as duas consultas da tabela pelo frontend e confirmar persist?ncia ap?s rein?cio.

N?o houve deploy AWS nesta prepara??o. O que foi confirmado ? a busca de classes PDM local,
com dados reais no PostgreSQL e respostas do backend, sem mock nesse caminho.

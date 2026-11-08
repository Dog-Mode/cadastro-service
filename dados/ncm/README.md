# Tabela NCM oficial

Arquivo público da Nomenclatura Comum do Mercosul, usado pela regra de Validação V-08 (o NCM existe
e está vigente). O arquivo é versionado aqui porque é público (plano D15).

| Campo | Valor |
|---|---|
| Fonte | Portal Único Siscomex, módulo Classif (portalunico.siscomex.gov.br) |
| Arquivo | `ncm_AAAA-MM-DD.json` — a data no nome é a data do download |
| Data do download | _preencher quando o arquivo for colocado nesta pasta_ |
| Formato esperado | JSON com a lista `Nomenclaturas`; cada item com `Codigo`, `Descricao`, `Data_Inicio`, `Data_Fim` (dd/mm/aaaa) |

Enquanto nenhum arquivo for carregado, a V-08 devolve "não verificado" e isso aparece no log da
validação; nada é reprovado por falta da tabela.

## Como carregar

Com o snapshot inicial publicado e `CADASTRO_STORAGE_URI` definido:

```bash
uv run cadastro-carregar-ncm --arquivo dados/ncm/ncm_AAAA-MM-DD.json
```

A carga só insere ou atualiza códigos (upsert por código); nenhuma linha é apagada. Só os códigos de
8 dígitos entram (capítulos, posições e subposições ficam de fora). Se o arquivo não tiver o formato
esperado, a carga para com uma mensagem dizendo o que está errado.

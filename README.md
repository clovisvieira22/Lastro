# Lastro

Analise de uso de tabelas e colunas no **Snowflake Standard Edition**.

Identifica tabelas e colunas que **usuarios finais nao consultam**, sem depender
de `ACCESS_HISTORY` (que exige Enterprise Edition).

O nome vem da ideia de separar o que sustenta a operacao do que so ocupa
espaco e queima credito: o lastro real do seu data warehouse.

## Como funciona

1. Monta o schema a partir do `INFORMATION_SCHEMA.COLUMNS`
2. Pre-expande views (`VIEW_DEFINITION`) para que leitura de view conte para as tabelas base
3. Varre `ACCOUNT_USAGE.QUERY_HISTORY`, excluindo contas de servico
4. Parseia cada query com **sqlglot**, em cascata:
   - `qualify()` com schema → tabelas **e** colunas resolvidas (atravessa CTE e subquery)
   - `build_scope()` → apenas tabelas
   - falha registrada e contabilizada
5. Cruza leitura x escrita e classifica em quadrantes

## Quadrantes

|                    | Lida               | Nunca lida            |
|--------------------|--------------------|-----------------------|
| **Carregada**      | SAUDAVEL           | DESPERDICIO DE ETL    |
| **Sem carga**      | HISTORICO EM USO   | CANDIDATA A DROP      |

`DESPERDICIO DE ETL` costuma dar mais retorno que `CANDIDATA A DROP`:
sao tabelas que consomem credito toda noite e ninguem le.

## Instalacao

```bash
pip install -r requirements.txt
```

## Configuracao

A autenticacao e por par de chaves (key-pair), nao por senha.

1. Gere o par de chaves:

```bash
python gerar_chave.py
```

O script pede a passphrase (ou le de `SFPRIVATE_KEY_PWD`), grava `rsa_key.p8`
e `rsa_key.pub`, e imprime o corpo da chave publica pronto para colar no
`ALTER USER ... SET RSA_PUBLIC_KEY='...'`.

2. Copie `.env.example` para `.env` e preencha com os dados do seu ambiente:

```bash
cp .env.example .env
```

`.env`, `rsa_key.p8` e `rsa_key.pub` estao no `.gitignore` e **nunca** devem
ser commitados.

3. Confira se a chave local bate com a registrada no Snowflake:

```bash
python fp.py
```

Compare o fingerprint impresso com o de
`DESC USER <seu_usuario>` (propriedade `RSA_PUBLIC_KEY_FP`).

## Uso

```bash
# Sempre comece por aqui: analisa sem gravar nada
python main.py --databases SEU_DATABASE --dias 365 --dry-run
```

```bash
# Grava os resultados em GOV_DB.GOV_SCHEMA
python main.py --databases SEU_DATABASE --dias 365
```

## ANTES DE CONFIAR NO RESULTADO

Olhe a **COBERTURA** no log. Ela e a metrica mais importante da ferramenta.

- **> 90%** — resultado utilizavel
- **70–90%** — utilizavel com revisao dos exemplos de falha
- **< 70%** — nao use para decidir drop; investigue as falhas primeiro

Ajuste `SERVICO_MANUAL` em `main.py`. Se uma conta de ETL nao estiver la,
as tabelas que ela escreve aparecem como "lidas" e o relatorio fica inutil
no sentido perigoso (esconde o problema em vez de revelar).

## Limitacoes conhecidas

- `QUERY_HISTORY` retem 365 dias. Processo anual pode nao aparecer.
- Power BI em modo import com cache: a tabela pode nao ser consultada por
  meses e ainda assim alimentar um relatorio ativo.
- `QUERY_TEXT` e truncado pelo Snowflake em queries muito longas; essas
  caem em falha de parse e entram na estatistica.
- Ler nao e a unica forma de uso. Confirme com o dono do dado antes de dropar.

## Sugestao de fluxo

Nao drope direto. Renomeie para um schema de quarentena, espere 60–90 dias
observando, e so entao remova.

"""
Orquestrador: analise de uso de tabelas e colunas no Snowflake.

Funciona em Standard Edition (nao depende de ACCESS_HISTORY).

Uso:
    python main.py --databases SEU_DATABASE --dias 365
    python main.py --databases SEU_DATABASE,OUTRO --dias 180 --dry-run
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime

import analise
import coleta
import conexao
import parser as p

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("uso")

# Contas de servico que ainda nao foram tipadas como SERVICE.
# AJUSTE PARA O SEU AMBIENTE.
SERVICO_MANUAL = [
    "INGESTION", "INGESTAO", "PBI_SERVICE",
    "SNOWFLAKE", "WORKSHEETS_APP_USER",
]

DDL = """
CREATE SCHEMA IF NOT EXISTS {db}.{sch};

CREATE TABLE IF NOT EXISTS {db}.{sch}.USO_TABELAS (
    full_name        VARCHAR,
    database_name    VARCHAR,
    schema_name      VARCHAR,
    table_name       VARCHAR,
    criada_em        TIMESTAMP_LTZ,
    alterada_em      TIMESTAMP_LTZ,
    linhas           NUMBER,
    bytes            NUMBER,
    ultimo_acesso    TIMESTAMP_LTZ,
    total_acessos    NUMBER,
    usuarios         VARCHAR,
    dias_sem_leitura NUMBER,
    dias_sem_carga   NUMBER,
    leitura          VARCHAR,
    escrita          VARCHAR,
    quadrante        VARCHAR,
    coletado_em      TIMESTAMP_NTZ
);

CREATE TABLE IF NOT EXISTS {db}.{sch}.USO_COLUNAS_OCIOSAS (
    full_name    VARCHAR,
    column_name  VARCHAR,
    data_type    VARCHAR,
    posicao      NUMBER,
    coletado_em  TIMESTAMP_NTZ
);

CREATE TABLE IF NOT EXISTS {db}.{sch}.USO_EXECUCOES (
    coletado_em   TIMESTAMP_NTZ,
    dias_janela   NUMBER,
    databases     VARCHAR,
    queries_total NUMBER,
    parse_completo NUMBER,
    parse_parcial NUMBER,
    parse_falha   NUMBER,
    parse_ignorada NUMBER,
    cobertura_pct FLOAT
);
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--databases", required=True,
                    help="Lista separada por virgula, ex: VENDAS,DW")
    ap.add_argument("--dias", type=int, default=365,
                    help="Janela do historico (max 365, retencao do ACCOUNT_USAGE)")
    ap.add_argument("--dry-run", action="store_true",
                    help="Analisa e imprime, sem gravar no Snowflake")
    args = ap.parse_args()

    dbs = [d.strip().upper() for d in args.databases.split(",") if d.strip()]
    inicio = datetime.now()

    con = conexao.conecta()
    cur = con.cursor()

    log.info("Montando schema a partir do INFORMATION_SCHEMA...")
    schema = coleta.monta_schema(cur, dbs)

    log.info("Lendo inventario de tabelas...")
    inventario = coleta.inventario_tabelas(cur, dbs)

    log.info("Pre-expandindo views...")
    defs = coleta.definicoes_views(cur, dbs)
    mapa_views, mapa_cols_views = p.expande_views(defs, schema)
    log.info("Views resolvidas: %d", len(mapa_views))

    log.info("Identificando contas de servico...")
    servico = coleta.usuarios_servico(cur, SERVICO_MANUAL)

    log.info("Varrendo QUERY_HISTORY (%d dias)...", args.dias)
    hist = coleta.historico_queries(cur, args.dias, servico)
    ag = analise.processa(hist, schema, mapa_views, mapa_cols_views)

    st = ag.stats
    total = st.get("total", 0) or 1
    cobertura = 100.0 * (st.get("completo", 0) + st.get("parcial", 0)) / total

    log.info("--- Cobertura do parser ---")
    log.info("  queries lidas      : %d", st.get("total", 0))
    log.info("  parseadas (unicas) : %d", st.get("parseadas", 0))
    log.info("  reaproveitadas     : %d", st.get("cache_hit", 0))
    log.info("  completo           : %d", st.get("completo", 0))
    log.info("  parcial (sem cols) : %d", st.get("parcial", 0))
    log.info("  ignoradas (DDL etc): %d", st.get("ignorada", 0))
    log.info("  falha              : %d", st.get("falha", 0))
    log.info("  COBERTURA          : %.1f%%", cobertura)

    if cobertura < 70:
        log.warning("Cobertura abaixo de 70%%. O relatorio pode marcar como "
                    "nao-usadas tabelas que na verdade estao em uso. "
                    "Revise os exemplos de falha antes de agir.")
    for erro, trecho in ag.exemplos_falha[:5]:
        log.warning("  falha: %s | %s", erro, trecho.replace("\n", " ")[:120])

    resultado = analise.classifica(inventario, ag)
    lidas = {r["full_name"] for r in resultado if r["total_acessos"] > 0}
    ociosas = analise.colunas_ociosas(cur, dbs, ag, lidas)

    from collections import Counter
    log.info("--- Quadrantes ---")
    for q, n in Counter(r["quadrante"] for r in resultado).most_common():
        log.info("  %-20s %d", q, n)
    log.info("Colunas ociosas em tabelas lidas: %d", len(ociosas))

    if args.dry_run:
        log.info("--dry-run: nada foi gravado.")
        for r in sorted(resultado, key=lambda x: -(x["bytes"] or 0))[:20]:
            log.info("  [%s] %s | %s linhas | ultimo acesso %s",
                     r["quadrante"], r["full_name"], r["linhas"], r["ultimo_acesso"])
        cur.close(); con.close()
        return 0

    log.info("Gravando resultados...")
    for stmt in DDL.format(db=conexao.GOV_DB, sch=conexao.GOV_SCHEMA).split(";"):
        if stmt.strip():
            cur.execute(stmt)

    agora = datetime.now()
    cur.execute(f"TRUNCATE TABLE {conexao.GOV_DB}.{conexao.GOV_SCHEMA}.USO_TABELAS")
    cur.executemany(
        f"""INSERT INTO {conexao.GOV_DB}.{conexao.GOV_SCHEMA}.USO_TABELAS VALUES
            (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        [(r["full_name"], r["database_name"], r["schema_name"], r["table_name"],
          r["criada_em"], r["alterada_em"], r["linhas"], r["bytes"],
          r["ultimo_acesso"], r["total_acessos"], r["usuarios"],
          r["dias_sem_leitura"], r["dias_sem_carga"],
          r["leitura"], r["escrita"], r["quadrante"], agora)
         for r in resultado])

    cur.execute(f"TRUNCATE TABLE {conexao.GOV_DB}.{conexao.GOV_SCHEMA}.USO_COLUNAS_OCIOSAS")
    if ociosas:
        cur.executemany(
            f"""INSERT INTO {conexao.GOV_DB}.{conexao.GOV_SCHEMA}.USO_COLUNAS_OCIOSAS
                VALUES (%s,%s,%s,%s,%s)""",
            [(c["full_name"], c["column_name"], c["data_type"], c["posicao"], agora)
             for c in ociosas])

    cur.execute(
        f"""INSERT INTO {conexao.GOV_DB}.{conexao.GOV_SCHEMA}.USO_EXECUCOES
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (agora, args.dias, ",".join(dbs), st.get("total", 0),
         st.get("completo", 0), st.get("parcial", 0),
         st.get("falha", 0), st.get("ignorada", 0), cobertura))

    cur.close(); con.close()
    log.info("Concluido em %s", datetime.now() - inicio)
    return 0


if __name__ == "__main__":
    sys.exit(main())
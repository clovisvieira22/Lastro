"""Leitura de metadados e historico de queries do Snowflake."""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)


def monta_schema(cur, databases: list[str]) -> dict:
    """Constroi o dicionario de schema exigido pelo sqlglot.qualify(),
    no formato {DB: {SCHEMA: {TABELA: {COLUNA: TIPO}}}}."""
    schema: dict = {}
    for db in databases:
        cur.execute(f"""
            SELECT table_schema, table_name, column_name, data_type
            FROM   {db}.INFORMATION_SCHEMA.COLUMNS
            WHERE  table_schema <> 'INFORMATION_SCHEMA'
        """)
        for sch, tab, col, tipo in cur.fetchall():
            schema.setdefault(db.upper(), {}) \
                  .setdefault(sch.upper(), {}) \
                  .setdefault(tab.upper(), {})[col.upper()] = tipo
    total = sum(len(t) for d in schema.values() for s in d.values() for t in [s])
    log.info("Schema montado: %d bancos, %d objetos", len(schema), total)
    return schema


def inventario_tabelas(cur, databases: list[str]) -> list[dict]:
    """Todas as tabelas fisicas, com data de criacao/alteracao e volume.
    CREATED reflete a ultima carga quando o ETL usa CREATE OR REPLACE."""
    linhas = []
    for db in databases:
        cur.execute(f"""
            SELECT table_catalog, table_schema, table_name,
                   created, last_altered, row_count, bytes
            FROM   {db}.INFORMATION_SCHEMA.TABLES
            WHERE  table_type = 'BASE TABLE'
              AND  table_schema NOT IN ('INFORMATION_SCHEMA')
        """)
        for cat, sch, tab, cri, alt, rows, byt in cur.fetchall():
            linhas.append({
                "full_name": f"{cat}.{sch}.{tab}".upper(),
                "database_name": cat, "schema_name": sch, "table_name": tab,
                "criada_em": cri, "alterada_em": alt,
                "linhas": rows, "bytes": byt,
            })
    log.info("Inventario: %d tabelas", len(linhas))
    return linhas


def definicoes_views(cur, databases: list[str]) -> dict[str, str]:
    """{NOME_COMPLETO: texto da view}, para pre-expansao."""
    defs: dict[str, str] = {}
    for db in databases:
        cur.execute(f"""
            SELECT table_catalog, table_schema, table_name, view_definition
            FROM   {db}.INFORMATION_SCHEMA.VIEWS
            WHERE  table_schema <> 'INFORMATION_SCHEMA'
        """)
        for cat, sch, nome, texto in cur.fetchall():
            defs[f"{cat}.{sch}.{nome}".upper()] = texto
    log.info("Views encontradas: %d", len(defs))
    return defs


def usuarios_servico(cur, extras: list[str]) -> set[str]:
    """Contas a excluir da analise: tipadas como SERVICE + lista manual."""
    nomes = {u.upper() for u in extras}
    try:
        cur.execute("""
            SELECT name FROM snowflake.account_usage.users
            WHERE deleted_on IS NULL
              AND UPPER(COALESCE(type,'')) IN ('SERVICE','LEGACY_SERVICE')
        """)
        nomes |= {r[0].upper() for r in cur.fetchall()}
    except Exception as e:
        log.warning("Nao foi possivel ler ACCOUNT_USAGE.USERS (%s). "
                    "Usando apenas a lista manual.", e)
    log.info("Contas de servico excluidas: %d", len(nomes))
    return nomes


def historico_queries(cur, dias: int, excluir: set[str],
                      lote: int = 20_000):
    """Gera lotes de (query_text, user_name, query_start_time, database, schema)
    de SELECTs executados por usuarios finais."""
    lista = ", ".join(f"'{u}'" for u in sorted(excluir)) or "''"
    cur.execute(f"""
        SELECT query_text, user_name, start_time,
               database_name, schema_name
        FROM   snowflake.account_usage.query_history
        WHERE  start_time >= DATEADD(day, -{int(dias)}, CURRENT_TIMESTAMP())
          AND  execution_status = 'SUCCESS'
          AND  query_type IN ('SELECT','CREATE_TABLE_AS_SELECT','INSERT','MERGE')
          AND  UPPER(user_name) NOT IN ({lista})
        ORDER  BY start_time
    """)
    while True:
        linhas = cur.fetchmany(lote)
        if not linhas:
            break
        yield linhas
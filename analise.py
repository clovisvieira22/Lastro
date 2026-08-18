"""Nucleo da analise: percorre o historico, parseia, agrega e classifica."""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import parser as p

log = logging.getLogger(__name__)


@dataclass
class Agregado:
    """Acumulador de uso, alimentado query a query."""
    tabela_ultimo: dict[str, datetime] = field(default_factory=dict)
    tabela_total: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    tabela_users: dict[str, set] = field(default_factory=lambda: defaultdict(set))
    coluna_ultimo: dict[tuple, datetime] = field(default_factory=dict)
    coluna_total: dict[tuple, int] = field(default_factory=lambda: defaultdict(int))
    stats: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    exemplos_falha: list = field(default_factory=list)

    def registra(self, tabelas, colunas, usuario, quando, peso=1):
        for t in tabelas:
            self.tabela_total[t] += peso
            self.tabela_users[t].add(usuario)
            if t not in self.tabela_ultimo or quando > self.tabela_ultimo[t]:
                self.tabela_ultimo[t] = quando
        for c in colunas:
            self.coluna_total[c] += peso
            if c not in self.coluna_ultimo or quando > self.coluna_ultimo[c]:
                self.coluna_ultimo[c] = quando


def processa(historico, schema, mapa_views, mapa_cols_views=None,
             db_padrao=None, schema_padrao=None):
    """historico: iteravel de lotes de tuplas
    (query_text, user_name, start_time, database_name, schema_name).

    Deduplica por hash do texto normalizado — queries de BI se repetem muito,
    entao o parse roda uma fracao do volume total."""
    ag = Agregado()
    cache: dict[str, p.ResultadoParse] = {}
    mapa_cols_views = mapa_cols_views or {}

    for lote in historico:
        for texto, usuario, quando, db_ctx, sch_ctx in lote:
            ag.stats["total"] += 1
            if not texto:
                ag.stats["vazia"] += 1
                continue

            h = p.hash_query(texto)
            r = cache.get(h)
            if r is None:
                r = p.analisa(texto, schema,
                              db_padrao=(db_ctx or db_padrao),
                              schema_padrao=(sch_ctx or schema_padrao))
                cache[h] = r
                ag.stats["parseadas"] += 1
                if r.nivel == "falha" and len(ag.exemplos_falha) < 30:
                    ag.exemplos_falha.append((r.erro, texto[:300]))
            else:
                ag.stats["cache_hit"] += 1

            ag.stats[r.nivel] += 1
            if r.nivel in ("falha", "ignorada"):
                continue

            # Uma leitura de view conta para as tabelas base dela
            tabelas = set(r.tabelas)
            colunas = set(r.colunas)
            for t in list(tabelas):
                if t in mapa_views:
                    tabelas |= mapa_views[t]
                    # colunas que a definicao da view le nas tabelas base
                    colunas |= mapa_cols_views.get(t, set())
            ag.registra(tabelas, colunas, usuario, quando)

    return ag


def classifica(inventario, ag, dias_alerta=(90, 180)):
    """Cruza inventario (escrita) com uso (leitura) e devolve os quadrantes."""
    agora = datetime.now().astimezone()
    d90, d180 = dias_alerta
    saida = []

    for t in inventario:
        nome = t["full_name"]
        ultimo = ag.tabela_ultimo.get(nome)
        criada = t["criada_em"]

        # Eixo leitura
        if ultimo is None:
            leitura = "NUNCA LIDA"
            dias_sem_leitura = None
        else:
            dias_sem_leitura = (agora - ultimo).days
            leitura = ("LIDA" if dias_sem_leitura <= d90
                       else f"SEM LEITURA >{d90}d" if dias_sem_leitura <= d180
                       else f"SEM LEITURA >{d180}d")

        # Eixo escrita (CREATE OR REPLACE do ETL atualiza CREATED)
        dias_sem_carga = (agora - criada).days if criada else None
        escrita = ("CARREGADA" if dias_sem_carga is not None and dias_sem_carga <= d180
                   else "SEM CARGA")

        if escrita == "CARREGADA" and leitura == "NUNCA LIDA":
            quadrante = "DESPERDICIO DE ETL"
        elif escrita == "SEM CARGA" and leitura == "NUNCA LIDA":
            quadrante = "CANDIDATA A DROP"
        elif escrita == "SEM CARGA":
            quadrante = "HISTORICO EM USO"
        else:
            quadrante = "SAUDAVEL"

        saida.append({
            **t,
            "ultimo_acesso": ultimo,
            "total_acessos": ag.tabela_total.get(nome, 0),
            "usuarios": ", ".join(sorted(ag.tabela_users.get(nome, set())))[:1000],
            "dias_sem_leitura": dias_sem_leitura,
            "dias_sem_carga": dias_sem_carga,
            "leitura": leitura,
            "escrita": escrita,
            "quadrante": quadrante,
        })
    return saida


def colunas_ociosas(cur, databases, ag, tabelas_lidas):
    """Colunas nunca referenciadas, em tabelas que SAO lidas.
    Colunas de tabelas nunca lidas sao ruido — a tabela inteira ja e o problema."""
    saida = []
    for db in databases:
        cur.execute(f"""
            SELECT table_catalog, table_schema, table_name,
                   column_name, data_type, ordinal_position
            FROM   {db}.INFORMATION_SCHEMA.COLUMNS
            WHERE  table_schema <> 'INFORMATION_SCHEMA'
        """)
        for cat, sch, tab, col, tipo, pos in cur.fetchall():
            nome = f"{cat}.{sch}.{tab}".upper()
            if nome not in tabelas_lidas:
                continue
            if (nome, col.upper()) in ag.coluna_total:
                continue
            saida.append({"full_name": nome, "column_name": col,
                          "data_type": tipo, "posicao": pos})
    return saida
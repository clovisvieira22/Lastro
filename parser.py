"""
Extracao de tabelas e colunas a partir de texto SQL, usando sqlglot.

Estrategia em cascata:
  1. qualify() com schema  -> tabelas + colunas resolvidas (melhor resultado)
  2. build_scope() puro    -> apenas tabelas (quando qualify falha)
  3. falha registrada      -> query contabilizada como nao-parseavel
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import build_scope

log = logging.getLogger(__name__)

DIALETO = "snowflake"

# Comandos que nao interessam para analise de leitura
PREFIXOS_IGNORADOS = (
    "SHOW", "DESC", "DESCRIBE", "USE", "SET", "ALTER", "GRANT", "REVOKE",
    "PUT", "GET", "REMOVE", "LIST", "COMMENT", "CALL", "BEGIN", "COMMIT",
    "ROLLBACK", "CREATE WAREHOUSE", "DROP",
)


@dataclass
class ResultadoParse:
    """Resultado da analise de uma query."""
    tabelas: set[str] = field(default_factory=set)
    colunas: set[tuple[str, str]] = field(default_factory=set)  # (tabela, coluna)
    nivel: str = "falha"        # 'completo' | 'parcial' | 'falha'
    erro: str | None = None


def hash_query(texto: str) -> str:
    """Hash do texto normalizado, para deduplicar antes de parsear."""
    norm = " ".join(texto.split()).upper()
    return hashlib.sha256(norm.encode("utf-8", "ignore")).hexdigest()[:32]


def deve_ignorar(texto: str) -> bool:
    t = texto.lstrip().upper()
    return t.startswith(PREFIXOS_IGNORADOS)


def _nome_completo(tabela: exp.Table) -> str | None:
    """Devolve DB.SCHEMA.TABELA em maiusculas. None se nao qualificada."""
    partes = [tabela.catalog, tabela.db, tabela.name]
    if not all(partes):
        return None
    return ".".join(p.upper() for p in partes)


def _tabelas_do_escopo(ast) -> set[str]:
    """Percorre a arvore de escopos e coleta apenas tabelas fisicas.
    CTEs e subqueries aparecem como sources mas nao sao exp.Table."""
    achadas: set[str] = set()
    raiz = build_scope(ast)
    if raiz is None:
        return achadas
    for escopo in raiz.traverse():
        for _, origem in escopo.sources.items():
            if isinstance(origem, exp.Table):
                nome = _nome_completo(origem)
                if nome:
                    achadas.add(nome)
    return achadas


def _colunas_do_escopo(ast) -> set[tuple[str, str]]:
    """So faz sentido apos qualify(): cada coluna carrega o alias da fonte,
    e o alias resolve para uma tabela fisica."""
    achadas: set[tuple[str, str]] = set()
    raiz = build_scope(ast)
    if raiz is None:
        return achadas
    for escopo in raiz.traverse():
        for col in escopo.find_all(exp.Column):
            origem = escopo.sources.get(col.table)
            if isinstance(origem, exp.Table):
                nome = _nome_completo(origem)
                if nome:
                    achadas.add((nome, col.name.upper()))
    return achadas


def analisa(texto: str, schema: dict | None = None,
            db_padrao: str | None = None,
            schema_padrao: str | None = None) -> ResultadoParse:
    """Analisa uma query. `schema` no formato aninhado do sqlglot:
    {"DB": {"SCHEMA": {"TABELA": {"COLUNA": "TIPO"}}}}

    db_padrao / schema_padrao suprem o contexto de USE DATABASE / USE SCHEMA,
    que nao aparece no texto da query."""
    if deve_ignorar(texto):
        return ResultadoParse(nivel="ignorada")

    try:
        ast = sqlglot.parse_one(texto, dialect=DIALETO)
    except Exception as e:
        return ResultadoParse(nivel="falha", erro=f"parse: {type(e).__name__}: {e}"[:400])

    if ast is None:
        return ResultadoParse(nivel="falha", erro="parse devolveu None")

    # Nivel 1: qualify com schema -> tabelas + colunas
    if schema:
        try:
            ast_q = qualify(ast.copy(), schema=schema, dialect=DIALETO,
                            catalog=db_padrao, db=schema_padrao)
            tabelas = _tabelas_do_escopo(ast_q)
            if tabelas:
                return ResultadoParse(tabelas=tabelas,
                                      colunas=_colunas_do_escopo(ast_q),
                                      nivel="completo")
            # qualify passou mas nao achou tabela fisica: nao contabilizar
            # como sucesso, cair para o nivel seguinte.
        except Exception as e:
            log.debug("qualify falhou, caindo para escopo simples: %s", e)

    # Nivel 2: apenas tabelas
    try:
        tabelas = _tabelas_do_escopo(ast)
        if tabelas:
            return ResultadoParse(tabelas=tabelas, nivel="parcial")
        return ResultadoParse(
            nivel="falha",
            erro="nenhuma tabela qualificada (query sem DB.SCHEMA e sem contexto informado)")
    except Exception as e:
        return ResultadoParse(nivel="falha", erro=f"escopo: {type(e).__name__}: {e}"[:400])


def expande_views(definicoes: dict[str, str], schema: dict | None = None,
                  profundidade_max: int = 5,
                  db_padrao: str | None = None,
                  schema_padrao: str | None = None
                  ) -> tuple[dict[str, set[str]], dict[str, set[tuple[str, str]]]]:
    """Recebe {NOME_COMPLETO_VIEW: texto_da_definicao}.

    Devolve dois mapas:
      - {VIEW: {tabelas fisicas de base}}
      - {VIEW: {(tabela, coluna) referenciadas pela definicao}}

    O segundo e essencial: sem ele, uma coluna usada apenas dentro de uma
    view aparece como nunca referenciada, e a ferramenta recomendaria
    remover uma coluna em uso."""
    tab_direto: dict[str, set[str]] = {}
    col_direto: dict[str, set[tuple[str, str]]] = {}
    for nome, texto in definicoes.items():
        if not texto:
            continue
        r = analisa(texto, schema, db_padrao, schema_padrao)
        chave = nome.upper()
        tab_direto[chave] = r.tabelas
        col_direto[chave] = r.colunas

    # Resolucao transitiva (view sobre view)
    tab_resolvido: dict[str, set[str]] = {}
    col_resolvido: dict[str, set[tuple[str, str]]] = {}
    for view in tab_direto:
        vistos: set[str] = set()
        pilha = [(view, 0)]
        bases: set[str] = set()
        cols: set[tuple[str, str]] = set()
        while pilha:
            atual, nivel = pilha.pop()
            if atual in vistos or nivel > profundidade_max:
                continue
            vistos.add(atual)
            cols |= col_direto.get(atual, set())
            for ref in tab_direto.get(atual, set()):
                if ref in tab_direto:
                    pilha.append((ref, nivel + 1))
                else:
                    bases.add(ref)
        tab_resolvido[view] = bases
        col_resolvido[view] = {c for c in cols if c[0] in bases}
    return tab_resolvido, col_resolvido
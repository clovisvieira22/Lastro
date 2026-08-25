"""
Lastro Lakehouse — Fase 1: diagnostico do lado Iceberg, via Trino.

SOMENTE LEITURA. Nao cria, nao altera e nao apaga nada.

Nao depende de historico de queries: tudo aqui sai dos metadados do proprio
Iceberg. O eixo "e lida?" exige event listener no Trino e entra na Fase 2 —
por isso este relatorio NUNCA diz que uma tabela pode ser removida. Ele mostra
desperdicio de armazenamento, que e mensuravel sem histórico.

Uso:
    python lastro_lakehouse.py --catalogo meu_iceberg
    python lastro_lakehouse.py --catalogo meu_iceberg --schema vendas
    python lastro_lakehouse.py --descobrir

Conexao (variaveis de ambiente ou .env):
    TRINO_HOST=trino.empresa.com
    TRINO_PORT=443
    TRINO_USER=seu_usuario
    TRINO_PASSWORD=...        (opcional; ativa autenticacao basica)
    TRINO_SCHEME=https        (http se cluster sem TLS)
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

MB = 1024 * 1024
GB = 1024 * MB


# ----------------------------------------------------------------------
# Conexao
# ----------------------------------------------------------------------
def conectar():
    try:
        from trino.dbapi import connect
        from trino.auth import BasicAuthentication
    except ImportError:
        raise SystemExit(
            "Falta o cliente do Trino. Instale com:\n"
            "    pip install -r requirements-lakehouse.txt"
        )

    host = os.getenv("TRINO_HOST")
    if not host:
        raise SystemExit("Defina TRINO_HOST (veja o cabecalho deste arquivo).")

    senha = os.getenv("TRINO_PASSWORD")
    scheme = os.getenv("TRINO_SCHEME", "https" if senha else "http")
    return connect(
        host=host,
        port=int(os.getenv("TRINO_PORT", "443" if scheme == "https" else "8080")),
        user=os.getenv("TRINO_USER", "lastro"),
        http_scheme=scheme,
        auth=BasicAuthentication(os.getenv("TRINO_USER", ""), senha) if senha else None,
    )


def q(cur, sql: str) -> list[tuple]:
    cur.execute(sql)
    return cur.fetchall()


# ----------------------------------------------------------------------
# Descoberta — responde sozinha o que precisariamos perguntar
# ----------------------------------------------------------------------
def descobrir(cur) -> list[tuple[str, str]]:
    versao = q(cur, "SELECT version()")[0][0]
    print(f"Trino {versao}")

    catalogos = q(cur, "SELECT catalog_name, connector_name "
                       "FROM system.metadata.catalogs ORDER BY 1")
    print(f"\n{len(catalogos)} catalogo(s):")
    for nome, conector in catalogos:
        marca = "  <- Iceberg" if conector == "iceberg" else ""
        print(f"  {nome:28} {conector}{marca}")
    return [(n, c) for n, c in catalogos if c == "iceberg"]


def listar_tabelas(cur, catalogo: str, schema: str | None) -> list[tuple[str, str]]:
    filtro = f"AND table_schema = '{schema}'" if schema else ""
    sql = f"""
        SELECT table_schema, table_name
        FROM {catalogo}.information_schema.tables
        WHERE table_type = 'BASE TABLE'
          AND table_schema NOT IN ('information_schema')
          {filtro}
        ORDER BY 1, 2
    """
    return [(s, t) for s, t in q(cur, sql)]


# ----------------------------------------------------------------------
# Coleta por tabela
# ----------------------------------------------------------------------
@dataclass
class Tabela:
    catalogo: str
    schema: str
    nome: str
    snapshots: int = 0
    primeiro_commit: datetime | None = None
    ultimo_commit: datetime | None = None
    arquivos: int = 0
    registros: int = 0
    bytes: int = 0
    achados: list[str] = field(default_factory=list)

    @property
    def full_name(self) -> str:
        return f"{self.catalogo}.{self.schema}.{self.nome}"

    @property
    def tamanho_medio_arquivo(self) -> float:
        return self.bytes / self.arquivos if self.arquivos else 0.0

    @property
    def dias_sem_escrita(self) -> int | None:
        if not self.ultimo_commit:
            return None
        agora = datetime.now(timezone.utc)
        ref = self.ultimo_commit
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)
        return (agora - ref).days


def coleta_tabela(cur, catalogo: str, schema: str, nome: str) -> Tabela:
    """
    Duas consultas por tabela. Usa o `summary` do snapshot em vez de $files:
    $files lista arquivo por arquivo e fica caro em tabela grande, enquanto o
    summary ja traz os totais consolidados.
    """
    t = Tabela(catalogo, schema, nome)
    base = f'{catalogo}.{schema}."{nome}$snapshots"'

    linhas = q(cur, f"SELECT count(*), min(committed_at), max(committed_at) FROM {base}")
    if linhas and linhas[0][0]:
        t.snapshots, t.primeiro_commit, t.ultimo_commit = linhas[0]

    # element_at devolve NULL em chave ausente; subscrito direto lancaria erro
    ult = q(cur, f"""
        SELECT element_at(summary, 'total-data-files'),
               element_at(summary, 'total-records'),
               element_at(summary, 'total-file-size-in-bytes')
        FROM {base}
        ORDER BY committed_at DESC
        LIMIT 1
    """)
    if ult:
        arq, reg, byt = ult[0]
        t.arquivos = int(arq or 0)
        t.registros = int(reg or 0)
        t.bytes = int(byt or 0)
    return t


# ----------------------------------------------------------------------
# Achados
# ----------------------------------------------------------------------
def avaliar(t: Tabela, args) -> None:
    if t.registros == 0 and t.arquivos == 0:
        t.achados.append("VAZIA")

    if t.arquivos >= args.min_arquivos:
        medio = t.tamanho_medio_arquivo
        if medio and medio < args.alvo_arquivo * MB:
            t.achados.append(
                f"SMALL FILES ({t.arquivos} arquivos, media {medio/MB:.1f} MB)")

    if t.snapshots > args.max_snapshots:
        t.achados.append(f"SNAPSHOTS ACUMULADOS ({t.snapshots})")

    d = t.dias_sem_escrita
    if d is not None and d > args.dias_sem_escrita:
        t.achados.append(f"SEM ESCRITA HA {d} DIAS")


def humano(n: float) -> str:
    for unidade, div in (("TB", GB * 1024), ("GB", GB), ("MB", MB), ("KB", 1024)):
        if n >= div:
            return f"{n/div:.1f} {unidade}"
    return f"{n:.0f} B"


# ----------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--catalogo", help="catalogo Iceberg a analisar")
    ap.add_argument("--schema", help="limita a um schema")
    ap.add_argument("--descobrir", action="store_true",
                    help="so lista versao e catalogos, e sai")
    ap.add_argument("--limite", type=int, default=0,
                    help="analisa no maximo N tabelas (0 = todas)")
    ap.add_argument("--alvo-arquivo", type=int, default=128,
                    help="tamanho alvo de arquivo em MB (padrao 128)")
    ap.add_argument("--min-arquivos", type=int, default=50,
                    help="ignora small files abaixo deste total de arquivos")
    ap.add_argument("--max-snapshots", type=int, default=100,
                    help="acima disso, marca snapshots acumulados")
    ap.add_argument("--dias-sem-escrita", type=int, default=180)
    args = ap.parse_args()

    con = conectar()
    cur = con.cursor()

    iceberg = descobrir(cur)
    if args.descobrir:
        return 0

    catalogo = args.catalogo
    if not catalogo:
        if len(iceberg) == 1:
            catalogo = iceberg[0][0]
            print(f"\nUsando o unico catalogo Iceberg: {catalogo}")
        else:
            print("\nInforme --catalogo (ha mais de um catalogo Iceberg).")
            return 1

    tabelas = listar_tabelas(cur, catalogo, args.schema)
    if args.limite:
        tabelas = tabelas[: args.limite]
    print(f"\n{len(tabelas)} tabela(s) a inspecionar em {catalogo}.\n")

    coletadas: list[Tabela] = []
    falhas: list[tuple[str, str]] = []
    for i, (schema, nome) in enumerate(tabelas, 1):
        print(f"\r  [{i}/{len(tabelas)}] {schema}.{nome[:40]:40}", end="", flush=True)
        try:
            t = coleta_tabela(cur, catalogo, schema, nome)
            avaliar(t, args)
            coletadas.append(t)
        except Exception as e:
            # Tabela nao-Iceberg no catalogo, permissao, ou versao sem a
            # metadata table. Nao engolir: entra na contagem de cobertura.
            falhas.append((f"{schema}.{nome}", str(e).replace("\n", " ")[:90]))
    print("\r" + " " * 78 + "\r", end="")

    # ---------------- Relatorio ----------------
    total_bytes = sum(t.bytes for t in coletadas)
    total_arq = sum(t.arquivos for t in coletadas)
    com_achado = [t for t in coletadas if t.achados]

    print("=" * 78)
    print("LASTRO LAKEHOUSE — diagnostico Iceberg")
    print("=" * 78)
    print(f"  tabelas lidas      : {len(coletadas)}")
    print(f"  armazenamento vivo : {humano(total_bytes)} em {total_arq:,} arquivos")
    if total_arq:
        print(f"  arquivo medio      : {humano(total_bytes/total_arq)}")

    print(f"\n  COBERTURA          : {100*len(coletadas)/max(len(tabelas),1):.1f}% "
          f"({len(falhas)} tabela(s) nao inspecionada(s))")
    if falhas:
        print("  Abaixo de 100% o relatorio esta incompleto — as tabelas que")
        print("  falharam podem conter justamente o maior desperdicio.")
        for nome, erro in falhas[:5]:
            print(f"    - {nome}: {erro}")
        if len(falhas) > 5:
            print(f"    ... e mais {len(falhas)-5}")

    if not com_achado:
        print("\nNenhum achado com os limiares atuais.")
        return 0

    print(f"\n{'-'*78}\n{len(com_achado)} tabela(s) com achado, "
          f"da maior para a menor:\n")
    for t in sorted(com_achado, key=lambda x: -x.bytes):
        print(f"  {t.full_name}")
        print(f"    {humano(t.bytes):>10} | {t.arquivos:,} arquivos | "
              f"{t.registros:,} registros | {t.snapshots} snapshots")
        for a in t.achados:
            print(f"    -> {a}")
        print()

    print("-" * 78)
    print("O QUE ESTE RELATORIO NAO DIZ")
    print("  Nada aqui indica que uma tabela pode ser removida. Sem historico")
    print("  de leitura (event listener do Trino, Fase 2) nao ha como saber se")
    print("  alguem consulta estas tabelas. SMALL FILES e SNAPSHOTS ACUMULADOS")
    print("  se resolvem com compactacao e expiracao, sem apagar dado.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

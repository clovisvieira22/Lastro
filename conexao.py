"""Conexao com o Snowflake via key-pair, lida do .env."""

from __future__ import annotations

import os

import snowflake.connector
from cryptography.hazmat.primitives import serialization
from dotenv import load_dotenv

load_dotenv()

SF_ACCOUNT   = os.getenv("SFACCOUNT")
SF_USER      = os.getenv("SFUSER")
SF_ROLE      = os.getenv("SFROLE")
SF_WAREHOUSE = os.getenv("SFWAREHOUSE")
SF_KEY_PATH  = os.getenv("SFPRIVATE_KEY_PATH")
SF_KEY_PWD   = os.getenv("SFPRIVATE_KEY_PWD")

# Onde as tabelas de resultado serao gravadas
GOV_DB     = os.getenv("GOV_DB", "SEU_DATABASE")
GOV_SCHEMA = os.getenv("GOV_SCHEMA", "GOVERNANCA")

_PKEY = None


def _chave() -> bytes:
    global _PKEY
    if _PKEY is None:
        with open(SF_KEY_PATH, "rb") as f:
            k = serialization.load_pem_private_key(
                f.read(), password=SF_KEY_PWD.encode() if SF_KEY_PWD else None)
        _PKEY = k.private_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption())
    return _PKEY


def conecta(database: str | None = None, schema: str | None = None):
    return snowflake.connector.connect(
        user=SF_USER,
        account=SF_ACCOUNT,
        private_key=_chave(),
        role=SF_ROLE,
        warehouse=SF_WAREHOUSE,
        database=database or GOV_DB,
        schema=schema or GOV_SCHEMA,
    )
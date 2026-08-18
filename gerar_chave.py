"""Gera o par de chaves RSA usado na autenticacao key-pair do Snowflake.

A passphrase vem de SFPRIVATE_KEY_PWD ou e pedida no prompt.
Nunca deixe a passphrase escrita neste arquivo.
"""

import getpass
import os

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from dotenv import load_dotenv

load_dotenv()

passphrase = os.getenv("SFPRIVATE_KEY_PWD") or getpass.getpass(
    "Passphrase para a chave privada (vazio = sem passphrase): ")

if passphrase:
    cifra = serialization.BestAvailableEncryption(passphrase.encode())
else:
    cifra = serialization.NoEncryption()

key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

with open("rsa_key.p8", "wb") as f:
    f.write(key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=cifra,
    ))

with open("rsa_key.pub", "wb") as f:
    f.write(key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ))

# Corpo pronto para colar no ALTER USER ... SET RSA_PUBLIC_KEY='...'
pub = open("rsa_key.pub").read().splitlines()
print("".join(l for l in pub if "PUBLIC KEY" not in l))

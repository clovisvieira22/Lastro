# fp.py
import os, base64, hashlib
from cryptography.hazmat.primitives import serialization
from dotenv import load_dotenv

load_dotenv()
path = os.getenv("SFPRIVATE_KEY_PATH")
pwd  = os.getenv("SFPRIVATE_KEY_PWD")

with open(path, "rb") as f:
    key = serialization.load_pem_private_key(
        f.read(), password=pwd.encode() if pwd else None)

der = key.public_key().public_bytes(
    encoding=serialization.Encoding.DER,
    format=serialization.PublicFormat.SubjectPublicKeyInfo)

print("SFUSER   =", os.getenv("SFUSER"))
print("SFACCOUNT=", os.getenv("SFACCOUNT"))
print("FP local =", "SHA256:" + base64.b64encode(hashlib.sha256(der).digest()).decode())

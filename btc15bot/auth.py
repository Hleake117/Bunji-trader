"""Signed Kalshi requests. The key is read from a file in the Bunji folder and never printed or logged."""
from __future__ import annotations

import base64
import re
import time
from pathlib import Path
from urllib.parse import urlparse

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
PEM = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)


def find_key_file(hint: str = "") -> Path:
    if hint:
        return Path(hint).expanduser()
    here = Path(__file__).resolve().parents[2]          # the Bunji folder
    for name in ("kalshi_key.txt", "Bunji.txt"):
        if (here / name).exists():
            return here / name
    for p in sorted(here.glob("*.txt")):
        if "PRIVATE KEY" in p.read_text(errors="ignore"):
            return p
    raise FileNotFoundError("No Kalshi key file found in the Bunji folder")


class Signer:
    def __init__(self, key_file: str = "") -> None:
        text = find_key_file(key_file).read_text()
        pem = PEM.search(text)
        kid = UUID.search(PEM.sub("", text))
        if not pem or not kid:
            raise ValueError("Key file must contain the API key ID and a PEM private key")
        self.key_id = kid.group(0)
        self._key = serialization.load_pem_private_key(pem.group(0).encode(), password=None)

    def headers(self, method: str, url_or_path: str) -> dict:
        path = urlparse(url_or_path).path if "://" in url_or_path else url_or_path.split("?")[0]
        ts = str(int(time.time() * 1000))
        msg = f"{ts}{method.upper()}{path}".encode()
        if isinstance(self._key, Ed25519PrivateKey):
            sig = self._key.sign(msg)
        else:
            sig = self._key.sign(msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                                  salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
        return {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode()}

    def __repr__(self) -> str:                     # never show the key
        return "Signer(<hidden>)"

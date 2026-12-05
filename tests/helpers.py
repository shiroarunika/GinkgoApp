"""Alat bantu tes: identitas palsu dan registry palsu.

Kode proyek menyimpan identitas kita di variabel modul (cipher._identity, shared._identity)
karena hanya ada SATU pengguna per proses. Untuk menguji percakapan dua pihak dalam satu
proses, `Party.active()` menukar identitas itu sementara.
"""
import base64
import os
from contextlib import contextmanager

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from networking import cipher, shared


def b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _raw_public(private) -> bytes:
    return private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


class Party:
    """Satu peer dengan seed Ed25519 sendiri; X25519 diturunkan persis seperti di cipher.py."""

    def __init__(self, peer_id: str):
        self.id = peer_id
        self.seed = os.urandom(32)
        self.ed_private = Ed25519PrivateKey.from_private_bytes(self.seed)
        self.pk = b64(_raw_public(self.ed_private))
        x_private = X25519PrivateKey.from_private_bytes(
            cipher._hkdf(self.seed, None, cipher.LABEL_X25519_IDENTITY))
        x_public = _raw_public(x_private)
        self.xpk = b64(x_public)
        self._cipher_identity = (x_private, x_public, self.xpk)
        self._shared_identity = (self.ed_private, self.pk)

    @contextmanager
    def active(self):
        """Selama blok ini, modul cipher/shared memakai identitas pihak ini."""
        old_cipher, old_shared = cipher._identity, shared._identity
        cipher._identity = self._cipher_identity
        shared._identity = self._shared_identity
        try:
            yield self
        finally:
            cipher._identity, shared._identity = old_cipher, old_shared


class FakeRegistry:
    """Hanya dua metode yang dipakai SecureChannel. Yang online/terbaru lebih dulu, seperti aslinya."""

    def __init__(self):
        self._peers = {}

    def add(self, party: Party, ip: str, online: bool = True):
        self._peers[party.id] = {"ip": ip, "xpk": party.xpk, "online": online, "order": len(self._peers)}

    def _sorted(self, items):
        return [(pid, d["xpk"]) for pid, d in
                sorted(items, key=lambda kv: (kv[1]["online"], kv[1]["order"]), reverse=True)]

    def keyed_peers_by_ip(self, ip):
        return self._sorted((pid, d) for pid, d in self._peers.items() if d["ip"] == ip)

    def all_keyed_peers(self):
        return self._sorted(self._peers.items())

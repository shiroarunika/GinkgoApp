"""No key material crosses this interface for a bound profile."""
from cryptography.fernet import InvalidToken

TAGS = (b"GVA1T", b"GVA1S")


class BoundVault:
    def __init__(self, blob):
        from data import _history_native
        self._call = _history_native.vault_call
        self.envelope = self._call(1, blob)
        if not self.envelope.startswith(TAGS):
            raise OSError("The service returned an invalid vault envelope.")
        if blob.startswith(TAGS) and self.envelope != blob:
            raise OSError("The service did not reopen the same protected vault.")

    def encrypt(self, data):
        return self._call(2, data)

    def decrypt(self, token):
        data = self._call(3, token)
        if data is None:
            raise InvalidToken
        return data

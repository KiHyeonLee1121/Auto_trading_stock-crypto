"""Secrets remain local; encryption key must be held outside the encrypted file."""

import logging
import os
import re
from pathlib import Path

from cryptography.fernet import Fernet


class Vault:
    def __init__(self, path, key):
        self.path = Path(path)
        self.cipher = Fernet(key)

    def write(self, secrets):
        import json

        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_bytes(self.cipher.encrypt(json.dumps(secrets).encode()))
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def read(self):
        import json

        return json.loads(self.cipher.decrypt(self.path.read_bytes()))


class InstanceLock:
    def __init__(self, path):
        self.path = Path(path)
        self.handle = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(self.path, "a+b")
        try:
            self.handle.seek(0)
            if os.name == "nt":
                import msvcrt

                if self.path.stat().st_size == 0:
                    self.handle.write(b"0")
                    self.handle.flush()
                    self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, BlockingIOError) as exc:
            self.handle.close()
            self.handle = None
            raise RuntimeError("Another trader process owns this data directory") from exc

    def release(self):
        if self.handle:
            self.handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle, fcntl.LOCK_UN)
            self.handle.close()
            self.handle = None


class RedactFilter(logging.Filter):
    def filter(self, record):
        message = record.getMessage()
        message = re.sub(r"(?i)(bearer\s+)[\w.\-]+", r"\1[REDACTED]", message)
        message = re.sub(
            r"(?i)((?:api[_-]?key|secret|token|authorization)\s*[=:]\s*)[^\s,;]+", r"\1[REDACTED]", message
        )
        record.msg = message
        record.args = ()
        return True

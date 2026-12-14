"""One-way, authenticated local signals. No camera data crosses this boundary."""
import hmac
import secrets
import socket
import time

LEVELS = ("low", "medium", "high")


def sign(key, value):
    body = f"{time.time_ns()}.{value}"
    return body + "." + hmac.digest(key, body.encode(), "sha256").hex()


def verify(key, message, age, previous):
    if not message.isascii() or len(message) > 128:
        return None
    parts = message.split(".")
    if len(parts) != 3 or not parts[0].isdigit():
        return None
    stamp, value, signature = parts
    expected = hmac.digest(key, f"{stamp}.{value}".encode(), "sha256").hex()
    if not hmac.compare_digest(signature, expected):
        return None
    if int(stamp) <= previous or not 0 <= time.time_ns() - int(stamp) <= age * 10**9:
        return None
    return int(stamp), value


class Receiver:
    def __init__(self):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket.bind(("127.0.0.1", 0))
        self.socket.setblocking(False)
        self.key = secrets.token_bytes(32)
        self.latest = 0

    def environment(self):
        return f"{self.socket.getsockname()[1]}:{self.key.hex()}"

    def pending(self):
        for _ in range(64):
            try:
                data = self.socket.recv(256)
            except OSError:
                return
            result = verify(self.key, data.decode("ascii", "replace"), 2, self.latest)
            if result:
                self.latest, action = result
                if action in (*LEVELS, "test"):
                    yield action

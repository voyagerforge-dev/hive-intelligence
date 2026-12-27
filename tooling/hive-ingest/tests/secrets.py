"""Synthetic credential files. No byte here is a real key, and no key here opens anything.

The PEM markers are assembled at run time, so that no secret scanner reads this source as a
leaked key.
"""
from __future__ import annotations

import base64
import json
import struct

# A recognisable value that must never appear in anything the tools write or return.
SECRET = base64.b64encode(b"FAKE-KEY-MATERIAL-" * 8).decode()


def pem(label: str = "PRIVATE KEY", body: str = SECRET, headers: str = "") -> str:
    lines = "\n".join(body[i:i + 64] for i in range(0, len(body), 64))
    return f"-----BEGIN {label}-----\n{headers}{lines}\n-----END {label}-----\n"


def service_account() -> str:
    return json.dumps({
        "type": "service_account",
        "project_id": "widget-test",
        "private_key_id": "0" * 40,
        "private_key": pem(),
        "client_email": "robot@widget-test.invalid",
    }, indent=2)


def oauth_client() -> str:
    return json.dumps({"installed": {"client_id": "widget.invalid", "client_secret": SECRET}})


def oauth_user() -> str:
    return json.dumps({"type": "authorized_user", "client_id": "widget.invalid",
                       "refresh_token": SECRET})


def env_file() -> str:
    return f"# service\nHOST=widget.invalid\nexport API_KEY={SECRET}\n"


DATABASE_INI = f"[database]\nhost=db\npassword={SECRET}\n"
CLIENT_INI = f"[client]\nuser=root\npassword={SECRET}"
LOGIN_NOTE = f"user: admin\npassword: {SECRET}\n"
HASH_VALUE = f"DB_PASSWORD=#{SECRET}\n"
# A literal value that has the shape of a shell variable name.
DOLLAR = "$FakeWidget0000"
PROSE = ("# Access\n\nThe password is rotated every month.\n\nPassword: ask the service desk.\n\n"
         "Never write the password down.\n")


def aws_credentials() -> str:
    return (f"[default]\naws_access_key_id = AKIAWIDGETFAKE000000\n"
            f"aws_secret_access_key = {SECRET}\n")


def kubeconfig(**user: str) -> str:
    lines = "".join(f"    {key}: {value}\n" for key, value in user.items())
    return ("apiVersion: v1\nkind: Config\nclusters:\n- name: widget\n  cluster:\n"
            "    server: https://widget.invalid\nusers:\n- name: robot\n  user:\n" + lines)


NETRC = f"# mail\nmachine widget.invalid\n  login robot\n  password {SECRET}\n"
PGPASS = f"# db\nwidget.invalid:5432:*:robot:{SECRET}\nlocalhost:*:app:app:pa\\:ss\n"


def _tlv(tag: int, body: bytes) -> bytes:
    if len(body) < 128:
        return bytes([tag, len(body)]) + body
    size = len(body).to_bytes((len(body).bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(size)]) + size + body


def _sequence(*parts: bytes) -> bytes:
    return _tlv(0x30, b"".join(parts))


def _integer(value: int) -> bytes:
    return _tlv(0x02, value.to_bytes(value.bit_length() // 8 + 1, "big"))


_PKCS7_DATA = _tlv(0x06, bytes.fromhex("2a864886f70d010701"))
_RSA = _tlv(0x06, bytes.fromhex("2a864886f70d010101"))
_PBES2 = _tlv(0x06, bytes.fromhex("2a864886f70d01050d"))
_BIG = int.from_bytes(b"\x7f" * 128, "big")


def pkcs12() -> bytes:
    """A PFX as far as its version and the type of its authenticated safe [RFC 7292]."""
    safe = _sequence(_PKCS7_DATA, _tlv(0xA0, _tlv(0x04, bytes(300))))
    return _sequence(_integer(3), safe, _sequence(bytes(0)))


def pkcs8() -> bytes:
    return _sequence(_integer(0), _sequence(_RSA, _tlv(0x05, b"")), _tlv(0x04, bytes(200)))


def pkcs8_encrypted() -> bytes:
    return _sequence(_sequence(_PBES2, _sequence()), _tlv(0x04, bytes(200)))


def pkcs1() -> bytes:
    return _sequence(_integer(0), _integer(_BIG), _integer(65537), _integer(_BIG))


def sec1() -> bytes:
    return _sequence(_integer(1), _tlv(0x04, bytes(32)), _tlv(0xA0, bytes(10)))


def rsa_public_key() -> bytes:
    return _sequence(_integer(_BIG), _integer(65537))


JKS = struct.pack(">III", 0xFEEDFEED, 2, 1) + bytes(40)
JCEKS = struct.pack(">III", 0xCECECECE, 2, 1) + bytes(40)
KEEPASS = bytes.fromhex("03d9a29a67fb4bb5") + bytes(40)
PUTTY = f"PuTTY-User-Key-File-3: ssh-ed25519\nEncryption: none\nPrivate-Lines: 1\n{SECRET}\n"

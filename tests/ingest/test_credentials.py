"""The credential files of the scan, and what is held back from Jev. Every value is invented."""
import hashlib
import json

import pytest

from hive.ingest.credentials import find_credential, holds_credentials, named_like_keys
from hive.ingest.handlers.base import Claim, Handler
from hive.ingest.jobs import JobStore
from hive.ingest.registry import Registry
from hive.ingest.scan import scan_folder
from hive.ingest.summary import coverage
from tests.ingest import builders as b
from tests.ingest import secrets as s


@pytest.mark.parametrize(("data", "kind"), [
    (s.service_account(), "service account key"),
    # A key file cut off before its closing brace is still a key file.
    (s.service_account()[:-3], "private key block"),
    (s.oauth_client(), "OAuth client secret"),
    (s.oauth_user(), "OAuth refresh token"),
    (json.dumps({"nested": [{"signing": s.pem()}]}), "private key block"),
    (s.pem(), "private key block"),
    (s.pem("RSA PRIVATE KEY"), "private key block"),
    (s.pem("EC PRIVATE KEY"), "private key block"),
    (s.pem("ENCRYPTED PRIVATE KEY"), "private key block"),
    (s.pem("RSA PRIVATE KEY", headers="Proc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,AA\n\n"),
     "private key block"),
    (s.pem("OPENSSH PRIVATE KEY"), "OpenSSH private key"),
    (s.pem("PGP PRIVATE KEY BLOCK", headers="Version: 1\n\n"), "PGP private key"),
    ("notes\r\n" + s.pem().replace("\n", "\r\n"), "private key block"),
    ("key: |\n" + "".join(f"    {line}\n" for line in s.pem().splitlines()), "private key block"),
    (chr(0xFEFF) + s.pem(), "private key block"),
    (s.pem().encode("utf-16"), "private key block"),
    (s.service_account().encode("utf-16"), "service account key"),
    (s.PUTTY, "PuTTY private key"),
    (s.pkcs12(), "PKCS#12 keystore"),
    (s.pkcs8(), "private key (DER)"),
    (s.pkcs8_encrypted(), "private key (DER)"),
    (s.pkcs1(), "private key (DER)"),
    (s.sec1(), "private key (DER)"),
    (s.JKS, "Java keystore"),
    (s.JCEKS, "Java keystore"),
    (s.KEEPASS, "KeePass database"),
    (s.env_file(), "settings file with secrets"),
    (f'DB_PASSWORD="{s.SECRET}"\r\n', "settings file with secrets"),
    (f"clientSecret = '{s.SECRET}' # note\n", "settings file with secrets"),
    (f'GITHUB_TOKEN={s.SECRET}\nBANNER="two\nlines"\n', "settings file with secrets"),
    (f"SECRET_KEY={s.SECRET}\n".encode("utf-16"), "settings file with secrets"),
    *((f"SMTP_HOST=widget.invalid\n{name}={s.SECRET}\n", "settings file with secrets")
      for name in ("DB_PASS", "SMTP_PASS", "dbPass", "DBPass", "MYSQL_PW", "DB_CREDS")),
    # The userinfo of a URL as RFC 3986 writes it, also with no user name.
    ("DATABASE_URL=postgres://app:s3cr3t%21@db.invalid:5432/app\n",
     "settings file with secrets"),
    ('export CACHE="redis://:s3cr3t@cache.invalid:6379/0"\n', "settings file with secrets"),
    (s.DATABASE_INI, "settings file with secrets"),
    (s.CLIENT_INI, "settings file with secrets"),
    (f"[prod]\r\npassword = {s.SECRET}\r\n", "settings file with secrets"),
    # A properties file that opens with a `#` line, which here is also a Velocity directive.
    (f'#set($env = "prod")\ndb.password={s.SECRET}\n', "settings file with secrets"),
    # python-dotenv reads `A=#x` as the value `#x`, and `A= #x` as empty.
    (s.HASH_VALUE, "settings file with secrets"),
    # Nothing expands `$name` in single quotes, in an INI section or in a URL of a dotenv file.
    (f"DB_PASSWORD='{s.DOLLAR}'\n", "settings file with secrets"),
    (f"[db]\npassword = {s.DOLLAR}\n", "settings file with secrets"),
    (f"DATABASE_URL=postgres://app:{s.DOLLAR}@db.invalid/app\n", "settings file with secrets"),
    (f"[default]\naws_secret_access_key = {s.DOLLAR}\n", "AWS access keys"),
    # python-dotenv and docker compose expand these forms to the literal that they carry.
    *((f"POSTGRES_PASSWORD=${{POSTGRES_PASSWORD{operator}FakeWidget0000}}\n",
       "settings file with secrets") for operator in (":-", "-", ":=")),
    ("DATABASE_URL=postgres://app:${PW:-FakeWidget0000}@db.invalid/app\n",
     "settings file with secrets"),
    ("[default]\naws_secret_access_key = ${S:-FakeWidget0000}\n", "AWS access keys"),
    (s.aws_credentials(), "AWS access keys"),
    ((f"[profile dev]\nregion = eu-west-1\ns3 =\n  max_concurrent = 4\n"
      f"aws_session_token={s.SECRET}\n"), "AWS access keys"),
    (s.kubeconfig(**{"client-key-data": s.SECRET}), "kubeconfig credentials"),
    (s.kubeconfig(**{"client-certificate-data": s.SECRET}), "kubeconfig credentials"),
    (s.kubeconfig(token=s.SECRET), "kubeconfig credentials"),
    (json.dumps({"kind": "Config", "users": [{"name": "r", "user": {"token": s.SECRET}}]}),
     "kubeconfig credentials"),
    (s.NETRC, "netrc password file"),
    (f"default login anonymous password {s.SECRET}\n", "netrc password file"),
    (s.PGPASS, "PostgreSQL password file"),
])
def test_a_credential_is_named_by_its_kind_only(data, kind):
    data = data.encode() if isinstance(data, str) else data
    assert find_credential(data, "settings.txt") == kind


@pytest.mark.parametrize("data", [
    b"",
    b"plain notes about a private key and where to keep it",
    # A document that names the marker holds no key.
    ("Paste the line -----BEGIN " + "PRIVATE KEY----- first, then the key.").encode(),
    s.pem(body="...your key here...").encode(),
    s.pem("CERTIFICATE").encode(),
    s.pem("PUBLIC KEY").encode(),
    json.dumps({"type": "service_account", "private_key": ""}).encode(),
    json.dumps({"properties": {"private_key": {"type": "string"}}}).encode(),
    json.dumps({"installed": {"version": "1.0"}}).encode(),
    json.dumps([1, 2, 3]).encode(),
    s.rsa_public_key(),
    b"0 is how this line starts, and it is not DER",
    b"\x30\x03\x02\x01\x05",
    b"\x30\x82\xff\xff\x02\x01\x03",
    b"PK\x03\x04" + bytes(40),
    b"{" * 100_000,
    # A document that quotes a secret setting among other text is not a settings file.
    f"# Setup\n\nPut this in the file:\n\n```\nAPI_KEY={s.SECRET}\n```\n".encode(),
    f"The file holds machine widget.invalid login robot password {s.SECRET}".encode(),
    f"Example: widget.invalid:5432:app:robot:{s.SECRET}\nand more words".encode(),
    b"HOST=widget.invalid\nMAX_TOKENS=100\nMONKEY=banana\n",
    b"API_KEY=\nTOKEN=${TOKEN}\nPASSWORD=<your password>\nSECRET= # set me\n",
    b"[default]\nregion = eu-west-1\noutput = json\n",
    s.PROSE.encode(),
    # Login notes are left to the masking of secrets inside text.
    s.LOGIN_NOTE.encode(),
    f"[prod]\npassword: {s.SECRET}\n".encode(),
    f"Admin password: {s.SECRET}\n".encode(),
    f"User name: admin\nPassword: {s.SECRET}\n".encode(),
    f"- user: admin\n- password: {s.SECRET}\n".encode(),
    b"TOKEN_URL=https://auth.invalid/token\nauthUri=https://auth.invalid/authorize\n",
    b"BYPASS=true\nCOMPASS=north\nPASSIVE=1\n",
    b"HOME_URL=https://widget.invalid:8443/a@b\nMIRROR=https://robot@widget.invalid/simple\n",
    b"DATABASE_URL=postgres://app:${PASS_FROM_VAULT}@db.invalid/app\n",
    (b"[app]\napi_key = ${API_KEY}\nDB_PASSWORD='${DB_PASSWORD}'\n"
     b"CLIENT_SECRET=\"${CLIENT_SECRET}\"\naws_secret_access_key = ${AWS_SECRET}\n"),
    b"Connect to postgres://app:s3cr3t@db.invalid/app from the shell.\n",
    s.kubeconfig(exec="widget-login").encode(),
    b"users: [unclosed",
    b"machine widget.invalid\nlogin robot\n",
    b"10:30:standup:room:four:extra\n",
])
def test_other_content_is_not_a_credential(data):
    assert find_credential(data, "notes.txt") is None


@pytest.mark.parametrize(("name", "kind"), [
    ("setup.md", None), ("SETUP.Markdown", None),
    ("setup.env", "settings file with secrets"), (".env", "settings file with secrets"),
])
def test_a_hash_line_is_a_heading_in_markdown_and_a_comment_elsewhere(name, kind):
    assert find_credential(f"# Setup\n\nAPI_KEY={s.SECRET}\n".encode(), name) == kind


def test_aws_keys_count_also_under_a_markdown_heading():
    assert find_credential(("# aws\n" + s.aws_credentials()).encode(), "aws.md") == (
        "AWS access keys")


# -- in the scan ---------------------------------------------------------------------------------

@pytest.fixture
def folder(tmp_path):
    root = tmp_path / "folder"
    b.write(root / "robot.json", s.service_account())
    b.write(root / "deploy" / "server.txt", s.pem("RSA PRIVATE KEY"))
    b.write(root / "store.p12", s.pkcs12())
    b.write(root / "notes.md", "# Widgets\n")
    return root


def test_files_that_only_speak_of_a_secret_stay_with_their_handlers(tmp_path):
    root = tmp_path / "folder"
    # An OAuth2 flow as OpenAPI 3 writes it, and a permission as a GitHub workflow writes it.
    b.write(root / "api.yaml",
            "openapi: 3.0.3\ninfo:\n  title: Widgets\n  version: '1'\ncomponents:\n"
            "  securitySchemes:\n    oauth:\n      type: oauth2\n      flows:\n"
            "        clientCredentials:\n          tokenUrl: https://auth.invalid/token\n"
            "          scopes: {}\n")
    b.write(root / "ci.yml", "on: push\npermissions:\n  id-token: write\n  contents: read\n")
    b.write(root / "notes.md", "# Notes\nToken: the bearer token is in vault\n")
    b.write(root / "plan.md", "# Plan\n\nKey: we ship in March.\nRisk: low.\n")
    store = JobStore(tmp_path / "jobs")
    ledger = _entries(store, scan_folder(root, store))
    assert [name for name, e in ledger.items() if e["state"] == "excluded"] == []
    assert (ledger["api.yaml"]["format"], ledger["api.yaml"]["handler"]) == ("openapi", "api")
    assert [ledger[n]["handler"] for n in ("notes.md", "plan.md")] == ["document", "document"]


class Nosy(Handler):
    """A handler that would take any file it is shown."""

    name = "nosy"

    def __init__(self):
        self.seen = []

    def claim(self, file):
        self.seen.append(file.relative)
        return Claim("certain", "takes everything")


def _entries(store, summary):
    return {e["path"]: e for e in store.load(summary["job"]).entries}


def test_a_credential_file_is_excluded_before_any_handler_sees_it(tmp_path, folder):
    store, nosy = JobStore(tmp_path / "jobs"), Nosy()
    ledger = _entries(store, scan_folder(folder, store, registry=Registry([nosy])))
    assert nosy.seen == ["notes.md"]
    for path, kind in (("robot.json", "service account key"),
                       ("deploy/server.txt", "private key block"),
                       ("store.p12", "PKCS#12 keystore")):
        entry = ledger[path]
        assert (entry["state"], entry["handler"], entry["reason"]) == (
            "excluded", None, f"credential: {kind}")
        assert (entry["format"], entry["evidence"], entry["claims"], entry["candidates"]) == (
            "credential", [], [], [])
        assert entry["extension_mismatch"] is None


@pytest.mark.parametrize("pin", ["path", "sha256"])
def test_a_pin_cannot_send_a_credential_to_a_handler(tmp_path, folder, pin):
    digest = hashlib.sha256((folder / "robot.json").read_bytes()).hexdigest()
    value = "robot.json" if pin == "path" else digest
    b.write(folder / "hive-ingest-routing.toml",
            f'[[pin]]\n{pin} = "{value}"\nhandler = "document"\n')
    store = JobStore(tmp_path / "jobs")
    summary = scan_folder(folder, store)
    entry = _entries(store, summary)["robot.json"]
    assert (entry["state"], entry["handler"], entry["pin"]) == ("excluded", None, None)
    assert summary["unused_pins"] == [{pin: value, "handler": "document"}]


def test_the_summary_counts_credentials_and_nothing_holds_a_value(tmp_path, folder):
    store = JobStore(tmp_path / "jobs")
    summary = scan_folder(folder, store)
    assert summary["credentials"]["count"] == 3
    assert sorted(g["kind"] for g in summary["credentials"]["groups"]) == [
        "PKCS#12 keystore", "private key block", "service account key"]
    written = [p.read_bytes() for p in (tmp_path / "jobs").rglob("*") if p.is_file()]
    assert written
    for text in (*written, json.dumps(summary).encode()):
        assert s.SECRET[:32].encode() not in text
    assert coverage(store, summary["job"]) == summary


def test_a_check_that_fails_keeps_the_file_from_every_handler(tmp_path, folder, monkeypatch):
    def broken(path):
        raise RuntimeError(f"boom {s.SECRET}")

    monkeypatch.setattr("hive.ingest.scan.credential_in", broken)
    store, nosy = JobStore(tmp_path / "jobs"), Nosy()
    ledger = _entries(store, scan_folder(folder, store, registry=Registry([nosy])))
    assert nosy.seen == []
    assert ledger["notes.md"]["state"] == "unhandled"
    # The error text may quote the file, so only its type is kept.
    assert ledger["notes.md"]["reason"] == "credential check failed: RuntimeError"


# -- held back from Jev -------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "Password", "API Key:", "Client Secret", "db_password", "Access Token",
    "pwd = invented1", '"token": "invented1"', "<password>invented1</password>",
    "<ns:apiKey>invented1</ns:apiKey>", "CREATE USER a IDENTIFIED BY invented1;",
    "jdbc:thin://user:invented1@db.example.invalid", "AKIAABCDEFGHIJKLMNOP",
])
def test_a_credential_or_its_label_is_held_back(text):
    assert holds_credentials(["Widget", text])


@pytest.mark.parametrize("text", [
    "Source Field", "Expected Result", "Confidential and Trade Secrets Notice",
    "Verify the Authorisation Number", "Basic Authentication", "<passwordPolicy/>",
    "Tokenised barcode", "https://example.invalid/path",
])
def test_ordinary_words_are_not(text):
    assert not holds_credentials([text])


@pytest.mark.parametrize(("path", "held"), [
    ("keys/server.pem", True), (".env", True), ("app/prod.env", True), ("id_rsa", True),
    ("Passwords/list.xlsx", True), ("design/Token Notes.txt", True),
    ("Tokenised Barcodes.xlsx", False), ("Secretariat plan.xlsx", False),
    ("Environment list.xlsx", False),
])
def test_a_file_named_like_keys(path, held):
    assert named_like_keys(path) is held

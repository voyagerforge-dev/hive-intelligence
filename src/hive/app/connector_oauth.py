"""Authlib authorization server for the single /mcp resource."""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from secrets import compare_digest
from typing import Any
from urllib.parse import urlsplit

from anyio import from_thread
from authlib.common.security import generate_token
from authlib.oauth2.rfc6749 import AuthorizationServer, ClientMixin, OAuth2Request, grants
from authlib.oauth2.rfc6749.errors import InvalidGrantError, InvalidRequestError, OAuth2Error
from authlib.oauth2.rfc6749.requests import BasicOAuth2Payload, JsonRequest
from authlib.oauth2.rfc6750 import BearerTokenGenerator
from authlib.oauth2.rfc7591 import ClientRegistrationEndpoint
from authlib.oauth2.rfc7591.errors import InvalidClientMetadataError
from authlib.oauth2.rfc7636 import CodeChallenge
from authlib.oauth2.rfc9207 import IssuerParameter
from cryptography.fernet import Fernet, InvalidToken
from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb
from starlette.responses import JSONResponse, Response

from .config import Settings, https_url
from .db import Identity, Store, _digest
from .oidc import OIDC_FAILURES, ProviderGrant, ProviderUnavailable, SignIn

ACCESS_SECONDS = 3600
SCOPE = "mcp"
LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
GRANT_TYPES = ("authorization_code", "refresh_token")
AUTH_METHODS = ("client_secret_basic", "client_secret_post", "none")
# Authlib's grant debug messages include the issued token dictionary.
for name in ("authorization_code", "refresh_token"):
    logging.getLogger(f"authlib.oauth2.rfc6749.grants.{name}").setLevel(logging.WARNING)


def _loopback_redirect(uri: str):
    parts = urlsplit(uri)
    if (parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS and parts.username is None
            and parts.password is None and not parts.fragment and not any(c.isspace() for c in uri)):
        if parts.port is not None and parts.port < 1:
            raise ValueError("invalid port")
        return parts
    return None


def _redirect_uri(uri: str) -> str:
    return uri if _loopback_redirect(uri) else https_url(uri)


def redirect_matches(registered: str, requested: str) -> bool:
    if registered == requested:
        return True
    try:
        known, asked = _loopback_redirect(registered), _loopback_redirect(requested)
    except ValueError:
        return False
    # RFC 8252 section 7.3: a loopback redirect may use any port; everything else must be exact.
    return bool(known and asked and known.hostname == asked.hostname
                and known.path == asked.path and known.query == asked.query)


@dataclass(repr=False)
class Client(ClientMixin):
    row: DictRow

    def get_client_id(self) -> str:
        return self.row["client_id"]

    def get_default_redirect_uri(self) -> None:
        return None  # Require an explicit, exact URI at both authorization and exchange.

    def check_redirect_uri(self, redirect_uri: str) -> bool:
        return any(redirect_matches(known, redirect_uri) for known in self.row["metadata"]["redirect_uris"])

    def get_allowed_scope(self, scope: str | None) -> str:
        return SCOPE

    def check_client_secret(self, client_secret: str) -> bool:
        stored = self.row["secret_hash"]
        return stored is not None and compare_digest(stored, _digest(client_secret))

    def check_endpoint_auth_method(self, method: str, endpoint: str) -> bool:
        return endpoint == "token" and method == self.row["metadata"]["token_endpoint_auth_method"]

    def check_response_type(self, response_type: str) -> bool:
        return response_type == "code"

    def check_grant_type(self, grant_type: str) -> bool:
        return grant_type in self.row["metadata"]["grant_types"]


@dataclass(repr=False)
class Credential:
    row: DictRow

    def get_scope(self) -> str:
        return SCOPE

    def get_redirect_uri(self) -> str:
        return self.row["redirect_uri"]

    @property
    def code_challenge(self) -> str:
        return self.row["challenge"]

    code_challenge_method = "S256"

    def check_client(self, client: Client) -> bool:
        return self.row["client_id"] == client.get_client_id()


class OAuthRequest(OAuth2Request):
    def __init__(self, method: str, url: str, params: dict[str, str], headers=None):
        super().__init__(method, url, headers=headers)
        self.payload = BasicOAuth2Payload(params)

    @property
    def form(self) -> Mapping[str, str]:
        return self.payload.data


class S256Only(CodeChallenge):
    def is_code_challenge_required(self, request) -> bool:
        return True

    def validate_code_challenge(self, grant, redirect_uri):
        data = grant.request.payload.data
        if data.get("code_challenge_method") != "S256" or not data.get("code_challenge"):
            raise InvalidRequestError("PKCE with S256 is required.")
        super().validate_code_challenge(grant, redirect_uri)


class CodeGrant(grants.AuthorizationCodeGrant):
    TOKEN_ENDPOINT_AUTH_METHODS = list(AUTH_METHODS)  # noqa: RUF012 - Authlib types it list[str]

    def save_authorization_code(self, code, request):
        self.server.save_code(code, request)

    def query_authorization_code(self, code, client):
        return self.server.lock_code(code, client)

    def authenticate_user(self, credential):
        return credential

    def delete_authorization_code(self, credential):
        self.server.conn.execute("DELETE FROM hive_app.oauth_codes WHERE code_hash = %s",
                                 (credential.row["code_hash"],))


class RefreshGrant(grants.RefreshTokenGrant):
    TOKEN_ENDPOINT_AUTH_METHODS = list(AUTH_METHODS)  # noqa: RUF012 - Authlib types it list[str]
    INCLUDE_NEW_REFRESH_TOKEN = True

    def authenticate_refresh_token(self, refresh_token):
        return self.server.lock_refresh(refresh_token, self.request.client)

    def authenticate_user(self, credential):
        return self.server.recheck_person(credential)

    def _validate_token_scope(self, token):
        pass  # The issued scope is always the one scope Hive has.

    def issue_token(self, user, refresh_token):
        # Authlib 1.10 intersects requested and allowed scopes in BearerTokenGenerator, so
        # forwarding an unknown requested scope would drop scope instead of issuing SCOPE.
        return self.generate_token(
            user=user,
            scope=refresh_token.get_scope(),
            include_refresh_token=self.INCLUDE_NEW_REFRESH_TOKEN,
        )

    def revoke_old_credential(self, credential):
        # save_token rotated the row and recorded this spent credential atomically.
        pass


class TemporarilyUnavailableError(OAuth2Error):
    error = "temporarily_unavailable"
    status_code = 503


def validate_metadata(data: dict[str, Any], *, default_auth: str = "none") -> dict[str, Any]:
    uris = data.get("redirect_uris")
    method = data.get("token_endpoint_auth_method", default_auth)
    name = data.get("client_name", "Assistant")
    grant_types = data.get("grant_types", list(GRANT_TYPES))
    response_types = data.get("response_types", ["code"])
    if (not isinstance(name, str) or not name.strip() or not name.isprintable() or len(name) > 120
            or method not in AUTH_METHODS or not isinstance(uris, list) or not 1 <= len(uris) <= 10
            or not isinstance(grant_types, list) or "authorization_code" not in grant_types
            or any(g not in GRANT_TYPES for g in grant_types) or response_types != ["code"]):
        raise InvalidClientMetadataError("Unsupported assistant client metadata.")
    if "software_statement" in data:
        raise InvalidClientMetadataError("Unsupported assistant client software statement.")
    try:
        for uri in uris:
            if (not isinstance(uri, str) or len(uri) > 1024 or not uri.isascii()
                    or not uri.isprintable() or "#" in uri or "\\" in uri):
                raise ValueError
            _redirect_uri(uri)
    except ValueError as error:
        raise InvalidClientMetadataError("Enter exact HTTPS or loopback redirect URIs.") from error
    return {"redirect_uris": uris, "token_endpoint_auth_method": method,
            "client_name": name, "grant_types": grant_types, "response_types": response_types,
            "scope": SCOPE}


class Registration(ClientRegistrationEndpoint):
    def authenticate_token(self, request):
        return True  # Registration is public; issuing a grant requires a verified person and consent.

    def extract_client_metadata(self, request):
        # Validate only metadata we support. Do not use untrusted links or software statements.
        return validate_metadata(request.payload.data)

    def save_client(self, client_info, client_metadata, request):
        self.server.insert_client(client_info, client_metadata, "dynamic")


class Issuer(IssuerParameter):
    """RFC 9207: name this server on every authorization response, so that an assistant that
    connects to more than one server can tell which one answered."""

    def __init__(self, issuer: str):
        self.issuer = issuer

    def get_issuer(self) -> str:
        return self.issuer


class Server(AuthorizationServer):
    # /oauth/authorize validates before company sign-in and oauth_error never redirects errors,
    # so deferring errors for anonymous users would render the consent page for invalid requests.
    defer_anonymous_errors = False

    def __init__(self, conn: Connection[DictRow], settings: Settings, sso: SignIn, cipher: Fernet):
        super().__init__()
        self.conn = conn
        self.settings = settings
        self.resource = f"{settings.public_origin}/mcp"
        self.sso = sso
        self.cipher = cipher
        self.register_grant(CodeGrant, [S256Only()])
        self.register_grant(RefreshGrant)
        self.register_endpoint(Registration)
        self.register_extension(Issuer(settings.public_origin))
        self.register_token_generator("default", BearerTokenGenerator(
            lambda **_: generate_token(48), lambda **_: generate_token(64), ACCESS_SECONDS,
        ))

    def create_oauth2_request(self, request):
        return request

    def create_json_request(self, request: JsonRequest) -> JsonRequest:
        return request

    def handle_response(self, status, body, headers) -> Response:
        if isinstance(body, dict):
            return JSONResponse(body, status_code=status, headers=dict(headers))
        return Response(status_code=status, headers=dict(headers))

    def send_signal(self, name, *args, **kwargs):
        pass

    def query_client(self, client_id) -> Client | None:
        row = self.conn.execute("SELECT * FROM hive_app.oauth_clients WHERE client_id = %s",
                                (client_id,)).fetchone()
        if not row or (row["source"] == "document" and
                       client_id not in self.settings.connector_client_metadata_ids):
            return None
        return Client(row)

    def insert_client(self, info, metadata, source: str) -> None:
        secret = info.get("client_secret")
        self.conn.execute(
            "INSERT INTO hive_app.oauth_clients VALUES (%s, %s, %s, %s)",
            (info["client_id"], _digest(secret) if secret else None, source, Jsonb(metadata)),
        )

    def save_document(self, client_id: str, metadata: dict[str, Any]) -> None:
        self.conn.execute(
            """INSERT INTO hive_app.oauth_clients VALUES (%s, NULL, 'document', %s)
               ON CONFLICT (client_id) DO UPDATE SET metadata = EXCLUDED.metadata
               WHERE oauth_clients.source = 'document'""", (client_id, Jsonb(metadata)),
        )

    def validate_resource(self, data: dict[str, str]) -> None:
        # Omission is unambiguous for clients that only support OAuth 2.0, not RFC 8707.
        if data.get("resource", self.resource) != self.resource:
            raise InvalidRequestError("The only resource is this installation's /mcp endpoint.")

    def save_code(self, code, request) -> None:
        grant: ProviderGrant = request.user
        identity = grant.identity
        self.conn.execute("DELETE FROM hive_app.oauth_codes WHERE expires_at <= now()")
        self.conn.execute("DELETE FROM hive_app.oauth_grants WHERE refresh_expires_at <= now()")
        self.conn.execute(
            """DELETE FROM hive_app.oauth_clients WHERE source = 'dynamic' AND NOT completed_grant
                   AND client_id <> %s AND created_at <= now() - interval '24 hours'
                   AND NOT EXISTS (SELECT 1 FROM hive_app.oauth_codes c
                                   WHERE c.client_id = oauth_clients.client_id)""",
            (request.client.get_client_id(),),
        )
        Store.see_person(self.conn, identity)
        self.conn.execute(
            """INSERT INTO hive_app.oauth_codes (code_hash, client_id, redirect_uri, challenge, resource,
                   subject, groups, display_name, upstream_credential) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (_digest(code), request.client.get_client_id(), request.payload.redirect_uri,
             request.payload.data["code_challenge"], self.resource, identity.subject,
             Jsonb(identity.groups), identity.display_name, self.cipher.encrypt(grant.refresh_token.encode())),
        )

    def lock_code(self, code, client) -> Credential | None:
        row = self.conn.execute(
            """SELECT * FROM hive_app.oauth_codes WHERE code_hash = %s AND client_id = %s AND resource = %s
               AND expires_at > statement_timestamp() FOR UPDATE""",
            (_digest(code), client.get_client_id(), self.resource),
        ).fetchone()
        if row and client.check_redirect_uri(row["redirect_uri"]):
            return Credential(row)
        return None

    def lock_refresh(self, refresh, client) -> Credential | None:
        hashed = _digest(refresh)
        row = self.conn.execute(
            """SELECT * FROM hive_app.oauth_grants WHERE refresh_hash = %s AND client_id = %s AND resource = %s
               AND refresh_expires_at > statement_timestamp() FOR UPDATE""",
            (hashed, client.get_client_id(), self.resource),
        ).fetchone()
        if row:
            return Credential(row)
        # RFC 9700 replay handling: after rotation, reuse invalidates the whole grant.
        self.conn.execute(
            """DELETE FROM hive_app.oauth_grants g USING hive_app.oauth_spent_refresh s
               WHERE g.id = s.grant_id AND s.refresh_hash = %s AND g.client_id = %s AND g.resource = %s""",
            (hashed, client.get_client_id(), self.resource),
        )
        return None

    def recheck_person(self, credential: Credential) -> Credential:
        row = credential.row
        try:
            upstream = self.cipher.decrypt(row["upstream_credential"]).decode()
            refreshed = from_thread.run(self.sso.refresh, row["subject"], upstream)
        except ProviderUnavailable as error:
            raise TemporarilyUnavailableError("Company sign-in is unavailable. Try again shortly.") from error
        except (*OIDC_FAILURES, InvalidToken) as error:
            raise InvalidGrantError("Sign in again to connect Hive.") from error
        Store.see_person(self.conn, refreshed.identity)
        return Credential({**row, "groups": refreshed.identity.groups,
                           "display_name": refreshed.identity.display_name,
                           "upstream_credential": self.cipher.encrypt(refreshed.refresh_token.encode())})

    def save_token(self, token, request):
        row = request.user.row
        access_hash = _digest(token["access_token"])
        # A code-only client has no usable refresh credential. Keep only its one-hour access.
        refresh = token.get("refresh_token")
        refresh_hash = _digest(refresh or generate_token(64))
        values = (access_hash, refresh_hash, Jsonb(row["groups"]), row["display_name"],
                  row["upstream_credential"], ACCESS_SECONDS)
        if "id" in row:
            self.conn.execute("INSERT INTO hive_app.oauth_spent_refresh VALUES (%s,%s)",
                              (row["refresh_hash"], row["id"]))
            self.conn.execute(
                """UPDATE hive_app.oauth_grants SET access_hash = %s, refresh_hash = %s, groups = %s,
                       display_name = %s, upstream_credential = %s,
                       access_expires_at = statement_timestamp() + make_interval(secs => %s) WHERE id = %s""",
                (*values, row["id"]),
            )
        else:
            self.conn.execute("UPDATE hive_app.oauth_clients SET completed_grant = true WHERE client_id = %s",
                              (row["client_id"],))
            self.conn.execute(
                """INSERT INTO hive_app.oauth_grants (access_hash, refresh_hash, groups, display_name,
                       upstream_credential, access_expires_at, client_id, resource, subject, refresh_expires_at)
                   VALUES (%s,%s,%s,%s,%s,statement_timestamp() + make_interval(secs => %s),%s,%s,%s,
                           statement_timestamp() + make_interval(secs => %s))""",
                (*values, row["client_id"], self.resource, row["subject"],
                 30 * 86400 if refresh else ACCESS_SECONDS),
            )

    def settings_client(self, name: str, redirect_uri: str) -> dict[str, str]:
        metadata = validate_metadata({"client_name": name, "redirect_uris": [redirect_uri]},
                                     default_auth="client_secret_post")
        info = {"client_id": generate_token(42), "client_secret": generate_token(48)}
        self.insert_client(info, metadata, "settings")
        return info

    def access_identity(self, token: str) -> Identity | None:
        row = self.conn.execute(
            """SELECT client_id, subject, groups, display_name FROM hive_app.oauth_grants
               WHERE access_hash = %s AND resource = %s AND access_expires_at > statement_timestamp()""",
            (_digest(token), self.resource),
        ).fetchone()
        if row and self.query_client(row["client_id"]):
            return Identity(row["subject"], tuple(row["groups"]), row["display_name"], platform=row["client_id"])
        return None


def oauth_error(error: OAuth2Error) -> Response:
    # Never redirect errors until Authlib has verified the client's exact redirect URI.
    return JSONResponse(dict(error.get_body()), status_code=error.status_code,
                        headers={"Cache-Control": "no-store"})

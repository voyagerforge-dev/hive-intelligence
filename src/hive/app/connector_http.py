"""HTTP and browser steps for the connector's OAuth authorization server."""

import json
import time
from collections.abc import Callable
from secrets import compare_digest, token_urlsafe
from urllib.parse import parse_qsl, urlsplit

import httpx
from authlib.oauth2.rfc6749.errors import InvalidClientError, InvalidRequestError, OAuth2Error
from authlib.oauth2.rfc6749.requests import JsonPayload, JsonRequest
from cryptography.fernet import Fernet
from fastapi import FastAPI, Request
from httpx import AsyncClient
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import QueryParams
from starlette.responses import Response

from .config import Settings
from .connector_oauth import (
    AUTH_METHODS,
    GRANT_TYPES,
    SCOPE,
    OAuthRequest,
    Server,
    oauth_error,
    validate_metadata,
)
from .db import Identity, Store
from .oidc import OIDC_FAILURES, ProviderGrant, SignIn

FLOW = "connector_flow"
FLOW_SECONDS = 300
BODY_LIMIT = 16_384


class ObjectPayload(JsonPayload):
    def __init__(self, data: dict):
        self._data = data

    @property
    def data(self) -> dict:
        return self._data


def _params(query: str) -> dict[str, str]:
    try:
        items = parse_qsl(query, keep_blank_values=True, max_num_fields=24, errors="strict")
    except ValueError as error:
        raise InvalidRequestError("Invalid request parameters.") from error
    data = dict(items)
    if len(data) != len(items) or any("\x00" in k or "\x00" in v for k, v in items):
        raise InvalidRequestError("Invalid or repeated request parameters.")
    return data


async def _body(request: Request, media_type: str) -> bytes:
    if request.headers.get("content-type", "").split(";", 1)[0].lower() != media_type:
        raise InvalidRequestError("Unsupported request content type.")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > BODY_LIMIT:
            raise InvalidRequestError("Request body is too large.")
        body.extend(chunk)
    return bytes(body)


async def _metadata_document(client_id: str) -> dict:
    # Only exact URLs approved by the installation can reach this function. Never
    # follow redirects, use ambient proxy credentials, or fetch URLs from the document.
    try:
        async with (
            AsyncClient(timeout=5, follow_redirects=False, trust_env=False) as http,
            http.stream("GET", client_id, headers={"Accept": "application/json"}) as response,
        ):
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > BODY_LIMIT:
                    raise ValueError
                body.extend(chunk)
        data = json.loads(body)
        if (not isinstance(data, dict) or data.get("client_id") != client_id
                or data.get("token_endpoint_auth_method", "none") != "none"):
            raise ValueError
        return validate_metadata(data)
    except (ValueError, httpx.HTTPError) as error:
        raise InvalidClientError(description="The client metadata document is unavailable or invalid.") from error


class ConnectorOAuth:
    def __init__(self, settings: Settings, store: Store, sso: SignIn, key: str) -> None:
        self.settings = settings
        self.store = store
        self.sso = sso
        self.cipher = Fernet(key)
        self.origin = settings.public_origin
        self.metadata_url = f"{self.origin}/.well-known/oauth-protected-resource/mcp"

    def _server(self, conn) -> Server:
        return Server(conn, self.settings, self.sso, self.cipher)

    def access_identity(self, token: str) -> Identity | None:
        with self.store.auth_transaction() as conn:
            return self._server(conn).access_identity(token)

    def register_settings_client(self, name: str, redirect_uri: str) -> dict[str, str]:
        with self.store.auth_transaction() as conn:
            return self._server(conn).settings_client(name, redirect_uri)

    def _authorization(self, params, *, document=None, user: ProviderGrant | None = None):
        with self.store.auth_transaction() as conn:
            server = self._server(conn)
            server.validate_resource(params)
            if document is not None:
                server.save_document(params["client_id"], document)
            wire_request = OAuthRequest("GET", f"{self.origin}/oauth/authorize", params)
            grant = server.get_consent_grant(wire_request)
            if user is not None:
                return server.create_authorization_response(wire_request, grant_user=user, grant=grant)
            return grant.request.client.row["metadata"]["client_name"]

    def _token(self, params, headers) -> Response:
        with self.store.auth_transaction() as conn:
            server = self._server(conn)
            server.validate_resource(params)
            return server.create_token_response(OAuthRequest("POST", f"{self.origin}/oauth/token", params, headers))

    def _register(self, data: dict) -> Response:
        with self.store.auth_transaction() as conn:
            request = JsonRequest("POST", f"{self.origin}/oauth/register")
            request.payload = ObjectPayload(data)
            return self._server(conn).create_endpoint_response("client_registration", request)

    def routes(self, app: FastAPI, consent_page: Callable[..., Response]) -> None:
        @app.get("/.well-known/oauth-protected-resource", include_in_schema=False)
        @app.get("/.well-known/oauth-protected-resource/mcp", include_in_schema=False)
        def resource_metadata() -> dict:
            return {"resource": f"{self.origin}/mcp", "authorization_servers": [self.origin],
                    "bearer_methods_supported": ["header"], "scopes_supported": [SCOPE]}

        @app.get("/.well-known/oauth-authorization-server", include_in_schema=False)
        def server_metadata() -> dict:
            return {"issuer": self.origin, "authorization_endpoint": f"{self.origin}/oauth/authorize",
                    "token_endpoint": f"{self.origin}/oauth/token",
                    "registration_endpoint": f"{self.origin}/oauth/register",
                    "client_id_metadata_document_supported": bool(self.settings.connector_client_metadata_ids),
                    "authorization_response_iss_parameter_supported": True,
                    "response_types_supported": ["code"], "grant_types_supported": list(GRANT_TYPES),
                    "code_challenge_methods_supported": ["S256"], "scopes_supported": [SCOPE],
                    "token_endpoint_auth_methods_supported": list(AUTH_METHODS)}

        @app.post("/oauth/register")
        async def register(request: Request) -> Response:
            try:
                data = json.loads(await _body(request, "application/json"))
                if not isinstance(data, dict):
                    raise InvalidRequestError("Expected a client metadata object.")
                return await run_in_threadpool(self._register, data)
            except OAuth2Error as error:
                return oauth_error(error)
            except (ValueError, RecursionError):
                return oauth_error(InvalidRequestError("Malformed JSON."))

        @app.post("/oauth/token")
        async def token(request: Request) -> Response:
            try:
                params = _params((await _body(request, "application/x-www-form-urlencoded")).decode("ascii"))
                if len(request.headers.getlist("authorization")) > 1 or request.url.query:
                    raise InvalidRequestError("Invalid token request.")
                return await run_in_threadpool(self._token, params, request.headers)
            except UnicodeDecodeError:
                return oauth_error(InvalidRequestError("Malformed form encoding."))
            except OAuth2Error as error:
                return oauth_error(error)

        @app.get("/oauth/authorize")
        async def authorize(request: Request) -> Response:
            try:
                query = request.url.query
                if len(query) > 1600 or not query.isascii():
                    raise InvalidRequestError("Authorization request is too large.")
                params = _params(query)
                client_id = params.get("client_id", "")
                metadata = None
                if client_id in self.settings.connector_client_metadata_ids:
                    metadata = await _metadata_document(client_id)
                client_name = await run_in_threadpool(self._authorization, params, document=metadata)
                provider_origin = await self.sso.authorization_origin()
            except OAuth2Error as error:
                return oauth_error(error)
            except OIDC_FAILURES:
                return oauth_error(InvalidRequestError("Company sign-in is unavailable."))
            csrf = token_urlsafe(32)
            request.session[FLOW] = {"query": query, "csrf": csrf, "started": int(time.time())}
            response = consent_page(request, client_name=client_name, csrf=csrf,
                                    redirect_host=urlsplit(params["redirect_uri"]).netloc)
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; "
                f"form-action 'self' {provider_origin}"
            )
            return response

        @app.post("/oauth/authorize")
        async def consent(request: Request) -> Response:
            try:
                form = _params((await _body(request, "application/x-www-form-urlencoded")).decode("ascii"))
                flow = request.session.get(FLOW)
                if flow is None or not _live(flow) or not compare_digest(
                    flow["csrf"].encode(), form.get("csrf", "").encode(),
                ):
                    return Response(status_code=403)
                if flow.get("state"):
                    return Response(status_code=400)
                response = await self.sso.begin_connector(request)
                state = QueryParams(urlsplit(response.headers["location"]).query)["state"]
                request.session[FLOW] = {**flow, "state": state}
                response.status_code = 303
                return response
            except (OAuth2Error, *OIDC_FAILURES):
                request.session.pop(FLOW, None)
                return oauth_error(InvalidRequestError("Could not start company sign-in."))

        @app.get("/oauth/callback")
        async def callback(request: Request) -> Response:
            flow = request.session.pop(FLOW, None)
            if not _live(flow) or not flow.get("state") or not compare_digest(
                flow["state"].encode(), request.query_params.get("state", "").encode(),
            ):
                return oauth_error(InvalidRequestError("Start connector sign-in again."))
            try:
                provider_grant = await self.sso.finish_connector(request)
                return await run_in_threadpool(self._authorization, _params(flow["query"]), user=provider_grant)
            except OAuth2Error as error:
                return oauth_error(error)
            except OIDC_FAILURES:
                return oauth_error(InvalidRequestError("Company sign-in failed. Start connector sign-in again."))


def _live(flow) -> bool:
    return bool(flow and 0 <= time.time() - flow["started"] <= FLOW_SECONDS)

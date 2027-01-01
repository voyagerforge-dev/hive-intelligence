"""OIDC authorization code flow; only validated ID-token claims establish identity."""

import time
from dataclasses import dataclass

import httpx2
from authlib.integrations.base_client import OAuthError
from authlib.integrations.starlette_client import OAuth
from joserfc.errors import JoseError
from starlette.requests import Request
from starlette.responses import RedirectResponse

from .config import Settings, https_url
from .db import Identity

OIDC_FAILURES = (OAuthError, JoseError, httpx2.HTTPError, KeyError, ValueError, TypeError, RuntimeError)


class ProviderUnavailable(Exception):
    """The company provider could not be reached or described; the refresh credential is not judged."""


@dataclass(frozen=True, repr=False)
class ProviderGrant:
    identity: Identity
    refresh_token: str


def _claim_text(value: object) -> str | None:
    return value if isinstance(value, str) and value.isprintable() and len(value) <= 256 else None


class SignIn:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.client = OAuth().register(
            "hive", client_id=settings.oidc_client_id,
            client_secret=settings.oidc_client_secret.get_secret_value(),
            server_metadata_url=f"{settings.oidc_issuer.rstrip('/')}/.well-known/openid-configuration",
            client_kwargs={"scope": "openid profile email", "code_challenge_method": "S256",
                           "timeout": 10, "token_endpoint_auth_method": "client_secret_basic"},
        )

    async def _check_discovery(self) -> dict:
        metadata = await self.client.load_server_metadata()
        if metadata.get("issuer") != self.settings.oidc_issuer:
            raise OAuthError(description="The discovery issuer does not match the installation")
        for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            https_url(metadata[key])
        return metadata

    async def authorization_origin(self) -> str:
        metadata = await self._check_discovery()
        url = httpx2.URL(metadata["authorization_endpoint"])
        return f"{url.scheme}://{url.netloc.decode('ascii')}"

    async def begin(self, request: Request) -> RedirectResponse:
        await self._check_discovery()
        destination = request.session.get("after_signin")
        request.session.clear()
        if destination:
            request.session["after_signin"] = destination
        request.session["signin_started"] = int(time.time())
        return await self.client.authorize_redirect(
            request, f"{self.settings.public_origin}/auth/callback"
        )

    async def begin_connector(self, request: Request) -> RedirectResponse:
        await self._check_discovery()
        request.session["connector_started"] = int(time.time())
        return await self.client.authorize_redirect(
            request, f"{self.settings.public_origin}/oauth/callback",
            scope="openid profile email offline_access", prompt="consent",
        )

    async def _finish(self, request: Request, key: str) -> tuple[Identity, dict]:
        started = request.session.pop(key, None)
        if not isinstance(started, int) or not 0 <= time.time() - started <= 300:
            raise OAuthError(description="The sign-in attempt expired")
        await self._check_discovery()
        token = await self.client.authorize_access_token(
            request, claims_options={"iss": {"essential": True,
                                            "values": [self.settings.oidc_issuer]}}, leeway=30,
        )
        claims = token.get("userinfo") if token.get("id_token") else None
        return self._identity(claims), token

    def _identity(self, claims: dict | None) -> Identity:
        if not claims or not (subject := _claim_text(claims.get("sub"))):
            raise OAuthError(description="Missing validated OIDC subject")
        groups = claims.get(self.settings.oidc_group_claim, [])
        if not isinstance(groups, list) or any(not _claim_text(group) for group in groups):
            raise OAuthError(description="Invalid OIDC groups")
        email = _claim_text(claims.get("email")) if claims.get("email_verified") is True else None
        return Identity(subject, tuple(dict.fromkeys(groups)), _claim_text(claims.get("name")), email)

    async def finish(self, request: Request) -> Identity:
        identity, _ = await self._finish(request, "signin_started")
        return identity

    async def finish_connector(self, request: Request) -> ProviderGrant:
        identity, token = await self._finish(request, "connector_started")
        refresh = token.get("refresh_token")
        if not isinstance(refresh, str) or not refresh:
            raise OAuthError(description="The provider did not grant offline access")
        return ProviderGrant(identity, refresh)

    async def refresh(self, subject: str, refresh_token: str) -> ProviderGrant:
        try:
            await self._check_discovery()
        except OIDC_FAILURES as error:
            raise ProviderUnavailable from error
        try:
            token = await self.client.fetch_access_token(
                grant_type="refresh_token", refresh_token=refresh_token,
            )
            claims = await self.client.parse_id_token(token, nonce=None, leeway=30)
        except httpx2.HTTPError as error:
            raise ProviderUnavailable from error
        identity = self._identity(claims)
        if identity.subject != subject:
            raise OAuthError(description="The refreshed subject does not match")
        refresh = token.get("refresh_token", refresh_token)
        if not isinstance(refresh, str) or not refresh:
            raise OAuthError(description="Invalid refresh credential")
        return ProviderGrant(identity, refresh)

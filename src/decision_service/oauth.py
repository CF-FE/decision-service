from asyncio import Lock
from contextvars import ContextVar
import hmac
import logging
import re

from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.jwt_issuer import JWTIssuer
from fastmcp.server.auth.providers.github import GitHubProvider
from joserfc.errors import JoseError
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.provider import AuthorizeError, TokenError
from mcp.server.auth.routes import build_metadata, build_resource_metadata_url, cors_middleware
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyHttpUrl, AnyUrl
from starlette.routing import Route

from .errors import APIError
from .oauth_storage import BoundedOAuthFileTreeStore
from .settings import Caller, PRIVATE_OAUTH_PREFIX

logger = logging.getLogger(__name__)
OAUTH_STORAGE_BYTES = 8 * 1024 * 1024
OAUTH_STORAGE_FILES = 512


class _SafeExchangeClient:
    def __init__(self, upstream):
        self.upstream = upstream

    def __getattr__(self, name):
        return getattr(self.upstream, name)

    async def fetch_token(self, **params):
        try:
            return await self.upstream.fetch_token(**params)
        except Exception as exc:
            logger.warning("GitHub OAuth token exchange failed (%s)", type(exc).__name__)
            # FastMCP displays the exchange error in the callback response.
            raise RuntimeError("GitHub did not complete the token exchange.") from None


class _ConfidentialAccessToken(AccessToken):
    """An upstream identity paired with a separately verified downstream grant."""


class _DecisionGitHubProvider(GitHubProvider):
    def __init__(self, *, confidential_clients, advertise_confidential, **kwargs):
        super().__init__(**kwargs)
        self._confidential_clients = confidential_clients
        self._advertise_confidential = advertise_confidential
        self._confidential_redirects = {str(client.redirect_uris[0]) for client in confidential_clients.values()}
        public = kwargs["issuer_url"]
        private_key = hmac.digest(kwargs["jwt_signing_key"].encode(),
                                  b"decision-service/confidential-oauth/v1", "sha256")
        # Legacy binaries retain the public issuer key. They cannot accept confidential tokens on rollback.
        self._confidential_issuer = JWTIssuer(public, public + "/mcp", private_key)
        self._private_flow = ContextVar("decision_confidential_oauth", default=False)
        self._exchange_locks = {client_id: Lock() for client_id in confidential_clients}

    def _create_upstream_oauth_client(self):
        return _SafeExchangeClient(super()._create_upstream_oauth_client())

    @property
    def jwt_issuer(self):
        return self._confidential_issuer if self._private_flow.get() else super().jwt_issuer

    async def _private_tokens(self, operation, *args):
        marker = self._private_flow.set(True)
        try:
            return await operation(*args)
        finally:
            self._private_flow.reset(marker)

    async def get_client(self, client_id):
        if client_id.startswith(PRIVATE_OAUTH_PREFIX):
            return self._confidential_clients.get(client_id)
        return await super().get_client(client_id)

    def _validate_client_redirect_uri(self, redirect_uri):
        # Consent and callback recheck a redirect saved by /authorize. The private client
        # record matches it exactly there; DCR continues to use the original allowlist.
        return str(redirect_uri) in self._confidential_redirects or super()._validate_client_redirect_uri(redirect_uri)

    async def authorize(self, client, params):
        if client.client_id in self._confidential_clients and (
            str(params.resource) != self._confidential_issuer.audience
        ):
            raise AuthorizeError("invalid_target", "The configured MCP resource is required.")
        return await super().authorize(client, params)

    async def exchange_authorization_code(self, client, authorization_code):
        exchange = super().exchange_authorization_code
        lock = self._exchange_locks.get(client.client_id)
        if lock is None:
            return await exchange(client, authorization_code)
        # The SDK consumes codes and rotates refresh records in this single-worker service.
        async with lock:
            if not await self.load_authorization_code(client, authorization_code.code):
                raise TokenError("invalid_grant", "Authorization code is no longer valid.")
            return await self._private_tokens(exchange, client, authorization_code)

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        exchange = super().exchange_refresh_token
        lock = self._exchange_locks.get(client.client_id)
        if lock is None:
            return await exchange(client, refresh_token, scopes)
        async with lock:
            return await self._private_tokens(exchange, client, refresh_token, scopes)

    async def load_access_token(self, token):
        try:
            claims = self._confidential_issuer.verify_token(token) if self._confidential_clients else None
        except JoseError:
            claims = None
        if claims is None:
            return await super().load_access_token(token)
        client_id = claims.get("client_id")
        if not isinstance(client_id, str) or client_id not in self._confidential_clients:
            return None
        verified = await self._private_tokens(super().load_access_token, token)
        # Use the verified downstream client ID. GitHub's upstream client_id is a user ID.
        if verified is None:
            return None
        return _ConfidentialAccessToken.model_validate({**verified.model_dump(), "client_id": client_id,
                                                        "token": token})

    async def revoke_token(self, token):
        if token.client_id in self._confidential_clients:
            await self._private_tokens(super().revoke_token, token)
            return
        await super().revoke_token(token)

    def get_routes(self, mcp_path=None):
        routes = super().get_routes(mcp_path)
        if not self._advertise_confidential:
            return routes
        # The SDK token endpoint already verifies client_secret_post for a confidential client record.
        # FastMCP's proxy discovery normally advertises only the public clients it creates by DCR.
        metadata = build_metadata(self.base_url, self.service_documentation_url,
                                  self.client_registration_options or ClientRegistrationOptions(),
                                  self.revocation_options or RevocationOptions())
        metadata.issuer = self.issuer_url
        metadata.authorization_response_iss_parameter_supported = True
        metadata.token_endpoint_auth_methods_supported = ["none", "client_secret_post"]
        methods = ["GET", "OPTIONS"]
        return [Route(route.path, cors_middleware(MetadataHandler(metadata).handle, methods), methods=methods)
                if route.path == "/.well-known/oauth-authorization-server" else route for route in routes]


class DecisionOAuth:
    def __init__(self, config, callers, state_dir):
        self.principals = {}
        for principal, scope in config.principals.items():
            candidates = [caller for caller in callers.values() if caller.caller_scope == scope]
            if (not principal.startswith("github:") or principal != principal.casefold()
                    or not candidates or any(caller != candidates[0] for caller in candidates[1:])):
                raise ValueError("OAuth principals must map to one existing caller policy")
            self.principals[principal] = candidates[0]

        public = str(config.public_base_url).rstrip("/")
        signing_key = config.signing_key.get_secret_value()
        client_id = config.client_id.get_secret_value()
        client_secret = config.client_secret.get_secret_value()
        if len(signing_key) < 43 or not client_id or not client_secret:
            raise ValueError("Independent OAuth credentials are required")
        self.confidential_callers = {}
        confidential_clients = {}
        secrets_in_use = {client_secret, signing_key, *callers}
        for downstream_id, spec in config.confidential_clients.items():
            try:
                secret = spec.client_secret_file.read_text(encoding="utf-8").rstrip("\r\n")
            except (OSError, ValueError):
                raise ValueError("Confidential OAuth credential file is unavailable") from None
            if not re.fullmatch(r"[A-Za-z0-9_-]{43,200}", secret) or secret in secrets_in_use:
                raise ValueError("Confidential OAuth requires an independent client secret")
            secrets_in_use.add(secret)
            if not spec.enabled:
                continue
            confidential_clients[downstream_id] = OAuthClientInformationFull(
                client_id=downstream_id, client_secret=secret, token_endpoint_auth_method="client_secret_post",
                redirect_uris=[AnyUrl(str(spec.redirect_uri))], grant_types=["authorization_code", "refresh_token"],
                response_types=["code"], application_type="web", scope="read:user",
            )
            self.confidential_callers[downstream_id] = (
                spec.github_principal, Caller(caller_scope=spec.caller_scope, project_ids=[spec.project_id],
                                              bank_ids=[], v1_enabled=False,
                                              v2_grants={spec.project_id: spec.permissions}),
            )
        storage = FernetEncryptionWrapper(
            BoundedOAuthFileTreeStore(state_dir, OAUTH_STORAGE_BYTES, OAUTH_STORAGE_FILES),
            source_material=signing_key,
            salt="decision-service/oauth-state",
        )
        self.provider = _DecisionGitHubProvider(
            client_id=client_id, client_secret=client_secret,
            base_url=public, issuer_url=public, resource_base_url=public,
            redirect_path="/auth/callback", required_scopes=["read:user"],
            jwt_signing_key=signing_key, client_storage=storage,
            require_authorization_consent=True, enable_cimd=False, forward_resource=False,
            allowed_client_redirect_uris=config.allowed_client_redirect_uris,
            confidential_clients=confidential_clients,
            advertise_confidential=bool(config.confidential_clients),
        )
        resource_metadata = build_resource_metadata_url(AnyHttpUrl(public + "/mcp"))
        self.challenge = f'Bearer resource_metadata="{resource_metadata}", scope="read:user"'
        # Discovery paths include the public prefix per RFC 8414 and RFC 9728.
        # The proxy strips the prefix only from the operational OAuth routes.
        prefix = (config.public_base_url.path or "").rstrip("/")
        metadata_paths = {
            "/.well-known/oauth-authorization-server" + prefix,
            "/.well-known/openid-configuration" + prefix,
            resource_metadata.path,
        }
        self.routes = [
            route for route in self.provider.get_routes("/mcp") if not route.path.startswith("/.well-known/")
        ] + [
            route for route in self.provider.get_well_known_routes("/mcp") if route.path in metadata_paths
        ]

    async def authenticate(self, authorization):
        scheme, _, bearer = (authorization or "").partition(" ")
        token = await self.provider.verify_token(bearer) if scheme.lower() == "bearer" and bearer else None
        if token is None or not set(self.provider.required_scopes).issubset(token.scopes):
            raise APIError("unauthenticated")
        login = (token.claims or {}).get("login")
        principal = "github:" + login.casefold() if isinstance(login, str) else None
        if isinstance(token, _ConfidentialAccessToken):
            downstream_id = token.client_id
            entry = self.confidential_callers.get(downstream_id)
            if entry is None or entry[0] != principal:
                raise APIError("forbidden_scope")
            caller = entry[1].model_copy()
            caller._oauth_principal = principal
            caller._oauth_client_id = downstream_id
            return caller
        caller = self.principals.get(principal)
        if caller is None:
            raise APIError("forbidden_scope")
        caller = caller.model_copy()
        caller._oauth_principal = principal
        return caller

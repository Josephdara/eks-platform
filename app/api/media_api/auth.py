import logging
import re

import jwt
from fastapi import Header, HTTPException

from .settings import Settings

log = logging.getLogger(__name__)

OWNER_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
REQUIRED_CLAIMS = ["exp", "iat", "iss", "sub", "token_use", "client_id"]
CLOCK_SKEW_SECONDS = 30


class Authenticator:
    """Accepts Cognito access tokens from one user pool and one app client.

    The check is local, so a revoked token stays usable until it expires.
    """

    def __init__(self, settings: Settings):
        self._issuer = settings.cognito_issuer
        self._client_id = settings.cognito_client_id
        self._keys = jwt.PyJWKClient(f"{settings.cognito_issuer}/.well-known/jwks.json", timeout=5)

    def owner(self, authorization: str | None = Header(default=None)) -> str:
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise _unauthorized()
        try:
            key = self._keys.get_signing_key_from_jwt(token)
        except jwt.PyJWKClientConnectionError:
            log.error("JWKS unreachable")
            raise HTTPException(status_code=503, detail="authentication unavailable") from None
        except (jwt.PyJWKClientError, jwt.InvalidTokenError) as error:
            log.info("token rejected: %s", type(error).__name__)
            raise _unauthorized() from None
        try:
            claims = jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                issuer=self._issuer,
                leeway=CLOCK_SKEW_SECONDS,
                options={"require": REQUIRED_CLAIMS},
            )
        except jwt.InvalidTokenError as error:
            log.info("token rejected: %s", type(error).__name__)
            raise _unauthorized() from None
        if claims["token_use"] != "access" or claims["client_id"] != self._client_id:
            log.info("token rejected: wrong token_use or client_id")
            raise _unauthorized()
        owner = claims["sub"]
        if not isinstance(owner, str) or not OWNER_ID.fullmatch(owner):
            log.info("token rejected: unusable sub")
            raise _unauthorized()
        return owner


def _unauthorized() -> HTTPException:
    return HTTPException(status_code=401, detail="invalid token", headers={"WWW-Authenticate": "Bearer"})

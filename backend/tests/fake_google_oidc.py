"""FAKE Google OpenID Connect provider for tests (httpx.MockTransport).

Signs real RS256 ID tokens with a throwaway RSA key and serves the matching JWKS, so the backend's
verification runs for real. `tamper` produces the bad tokens the security tests expect to be refused.
Not real Google behaviour beyond the documented request/response shapes.
"""

import base64
import hashlib
import json
import time
from urllib.parse import parse_qs

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from backend.config import get_settings
from backend.services import google_signin as gs

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KID = "fake-kid-1"


def _jwk(key, kid):
    return {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())), "kid": kid, "alg": "RS256", "use": "sig"}


class FakeGoogleOIDC:
    def __init__(self):
        self.claims: dict = {}
        self.nonce: str | None = None
        self.challenge: str | None = None
        self.tamper: str | None = None
        self.token_status = 200
        self.token_requests: list[dict] = []
        self.jwks_requests = 0

    def id_token(self) -> str:
        now = int(time.time())
        s = get_settings()
        claims = {"iss": "https://accounts.google.com", "aud": s.google_client_id, "azp": s.google_client_id,
                  "iat": now, "exp": now + 3600, "nonce": self.nonce, **self.claims}
        key, kid, alg = _KEY, KID, "RS256"
        t = self.tamper
        if t == "aud":
            claims["aud"] = "someone-else.apps.googleusercontent.com"
        elif t == "azp":
            claims["azp"] = "someone-else.apps.googleusercontent.com"
        elif t == "iss":
            claims["iss"] = "https://evil.example.com"
        elif t == "expired":
            claims.update(iat=now - 7200, exp=now - 3600)
        elif t == "nonce":
            claims["nonce"] = "not-the-nonce"
        elif t == "no_nonce":
            claims.pop("nonce")
        elif t == "signature":
            key = _OTHER_KEY  # same kid, wrong key
        elif t == "unknown_kid":
            kid = "rotated-away"
        elif t == "hs256":
            return jwt.encode(claims, "client-secret-as-hmac-key-confusion-attempt-0123456789", algorithm="HS256", headers={"kid": KID})
        elif t == "none":
            head = base64.urlsafe_b64encode(json.dumps({"alg": "none", "kid": KID}).encode()).rstrip(b"=").decode()
            body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
            return f"{head}.{body}."
        return jwt.encode(claims, key, algorithm=alg, headers={"kid": kid})

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(gs.JWKS_URL):
            self.jwks_requests += 1
            return httpx.Response(200, json={"keys": [_jwk(_KEY, KID)]})
        if url.startswith(gs.TOKEN_URL):
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_requests.append(form)
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant"})
            verifier = form.get("code_verifier", "")
            pkce_ok = self.challenge == base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            if (form.get("code") != "oidc-code" or not pkce_ok or form.get("grant_type") != "authorization_code"
                    or form.get("redirect_uri") != get_settings().google_login_callback):
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "ya29.ACCESS-SECRET", "expires_in": 3599, "token_type": "Bearer",
                                             "scope": "openid email profile", "id_token": self.id_token()})
        return httpx.Response(404, json={"error": "unknown fake path"})

    def install(self):
        gs.set_transport(httpx.MockTransport(self.handler))
        return self

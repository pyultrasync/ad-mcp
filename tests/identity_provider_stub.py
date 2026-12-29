"""An invented identity provider on 127.0.0.1: publishes its metadata and keys, signs tokens.

Imported by name from the test modules. Every key is generated in memory when a test asks for it.
"""

import contextlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import jwt
from cryptography.hazmat.primitives.asymmetric import ec

SUBJECT = "synthetic-subject"
CLIENT = "synthetic-client"
METADATA = "/.well-known/oauth-authorization-server"


def new_key():
    return ec.generate_private_key(ec.SECP256R1())


class Provider:
    def __init__(self, port, path):
        base = f"http://127.0.0.1:{port}"
        self.issuer = base + path
        self.metadata_path = METADATA + path
        self.metadata = {"issuer": self.issuer, "jwks_uri": f"{base}/keys"}
        self.keys_status = 200
        self.requests = []
        self.signing = {}
        self.publish("k1")

    def publish(self, kid):
        self.signing[kid] = new_key()

    def answer(self, path):
        """The status and JSON body for one GET."""
        if path == self.metadata_path:
            return 200, self.metadata
        if path == "/keys":
            to_jwk = jwt.algorithms.ECAlgorithm.to_jwk
            keys = [
                {**to_jwk(key.public_key(), as_dict=True), "kid": kid, "alg": "ES256"}
                for kid, key in self.signing.items()
            ]
            return self.keys_status, {"keys": keys}
        return 404, {}

    def token(self, audience, *, kid="k1", key=None, algorithm="ES256", **changes):
        """A token for ``audience``; a claim changed to None is left out."""
        claims = {
            "iss": self.issuer,
            "aud": audience,
            "sub": SUBJECT,
            "client_id": CLIENT,
            "exp": int(time.time()) + 600,
            **changes,
        }
        return jwt.encode(
            {name: value for name, value in claims.items() if value is not None},
            self.signing[kid] if key is None else key,
            algorithm=algorithm,
            headers={"kid": kid},
        )


@contextlib.contextmanager
def running(path=""):
    """Serve one provider whose issuer has ``path``, and stop it on exit."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            provider.requests.append(self.path)
            status, payload = provider.answer(self.path)
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        provider = Provider(server.server_address[1], path)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield provider
        finally:
            server.shutdown()
            thread.join(10)

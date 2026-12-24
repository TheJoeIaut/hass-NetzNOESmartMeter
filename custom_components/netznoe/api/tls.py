"""TLS handling for the Netz NO portal.

Since 2026-12-23 the portal sends only its own certificate and leaves out the
intermediate that signed it. Browsers fetch a missing intermediate themselves,
Python does not, so every connection fails with "unable to get local issuer
certificate". The intermediate is therefore shipped with the integration.

Verification stays fully enabled. The intermediate only helps to build the
chain, which still has to end at a root certificate trusted by certifi.
"""

from __future__ import annotations

import ssl
from pathlib import Path
from typing import Any

import certifi
from requests.adapters import HTTPAdapter

INTERMEDIATE_CA_FILE = Path(__file__).parent / "rapidssl_tls_rsa_ca_g1.pem"


def create_ssl_context(
    intermediate: Path = INTERMEDIATE_CA_FILE, roots: str | None = None
) -> ssl.SSLContext:
    """Return a verifying context that knows the missing intermediate."""
    context = ssl.create_default_context(cafile=roots or certifi.where())
    context.load_verify_locations(cafile=str(intermediate))
    # Python 3.13+ accepts any certificate in the store as a trust anchor.
    # Without this the intermediate would be trusted even if its root is not.
    context.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN
    return context


class IntermediateCAAdapter(HTTPAdapter):
    """HTTP adapter that verifies servers using the given SSL context."""

    def __init__(self, ssl_context: ssl.SSLContext, **kwargs: Any) -> None:
        """Keep the context, since the base class builds its pool right away."""
        self._ssl_context = ssl_context
        super().__init__(**kwargs)

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        """Create the connection pool with the custom context."""
        kwargs["ssl_context"] = self._ssl_context
        super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, *args: Any, **kwargs: Any) -> Any:
        """Use the custom context for connections through a proxy as well."""
        kwargs["ssl_context"] = self._ssl_context
        return super().proxy_manager_for(*args, **kwargs)

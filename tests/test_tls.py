"""Tests for connecting to a server that omits its intermediate certificate."""

import ssl
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import certifi
import pytest
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from custom_components.netznoe.api.tls import (
    INTERMEDIATE_CA_FILE,
    IntermediateCAAdapter,
    create_ssl_context,
)


def issue(name, issuer=None, *, ca=True):
    """Issue a certificate, self-signed unless an issuer is given."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    issuer_cert, issuer_key = issuer or (None, key)
    now = datetime.now(UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer_cert.subject if issuer_cert else subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()),
            critical=False,
        )
    )
    if ca:
        usage = x509.KeyUsage(
            digital_signature=True,
            content_commitment=False,
            key_encipherment=False,
            data_encipherment=False,
            key_agreement=False,
            key_cert_sign=True,
            crl_sign=True,
            encipher_only=False,
            decipher_only=False,
        )
        builder = builder.add_extension(usage, critical=True)
    else:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False
        )
    return builder.sign(issuer_key, hashes.SHA256()), key


def write_pem(path, cert, key=None):
    """Write a certificate, and its key if given, to one PEM file."""
    data = cert.public_bytes(serialization.Encoding.PEM)
    if key:
        data += key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    path.write_bytes(data)
    return path


class Handler(BaseHTTPRequestHandler):
    """Answer every request with an empty 200."""

    def do_GET(self):
        """Answer a GET request."""
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        """Keep the test output quiet."""


@pytest.fixture
def incomplete_chain(tmp_path, monkeypatch):
    """Serve only the leaf certificate, like the portal does."""
    root = issue("Test Root")
    intermediate = issue("Test Intermediate", root)
    leaf = issue("localhost", intermediate, ca=False)
    root_file = write_pem(tmp_path / "root.pem", root[0])
    intermediate_file = write_pem(tmp_path / "intermediate.pem", intermediate[0])
    monkeypatch.setenv("NO_PROXY", "localhost")
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    monkeypatch.delenv("CURL_CA_BUNDLE", raising=False)

    server = HTTPServer(("localhost", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(write_pem(tmp_path / "leaf.pem", *leaf))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"https://localhost:{server.server_port}/", root_file, intermediate_file
    server.shutdown()
    server.server_close()


def test_fails_without_the_intermediate(incomplete_chain):
    """Trusting the root alone reproduces the reported error."""
    url, root_file, _ = incomplete_chain
    with pytest.raises(requests.exceptions.SSLError, match="local issuer"):
        requests.get(url, verify=str(root_file), timeout=5)


def test_connects_with_the_intermediate(incomplete_chain):
    """The shipped intermediate completes the chain."""
    url, root_file, intermediate_file = incomplete_chain
    session = requests.Session()
    session.mount(
        url,
        IntermediateCAAdapter(create_ssl_context(intermediate_file, str(root_file))),
    )
    assert session.get(url, timeout=5).status_code == 200


def test_intermediate_alone_is_not_trusted(incomplete_chain):
    """A chain whose root is not trusted is still rejected."""
    url, _, intermediate_file = incomplete_chain
    session = requests.Session()
    session.mount(url, IntermediateCAAdapter(create_ssl_context(intermediate_file)))
    with pytest.raises(requests.exceptions.SSLError):
        session.get(url, timeout=5)


def test_shipped_intermediate_is_signed_by_a_certifi_root():
    """The bundled file is the right CA and chains to a trusted root."""
    cert = x509.load_pem_x509_certificate(INTERMEDIATE_CA_FILE.read_bytes())
    assert "CN=RapidSSL TLS RSA CA G1" in cert.subject.rfc4514_string()
    with open(certifi.where(), "rb") as file:
        roots = x509.load_pem_x509_certificates(file.read())
    root = next(root for root in roots if root.subject == cert.issuer)
    cert.verify_directly_issued_by(root)


def test_context_is_used_through_a_proxy():
    """Proxied connections get their own pool, which needs the context too."""
    context = create_ssl_context()
    manager = IntermediateCAAdapter(context).proxy_manager_for("http://proxy:3128")
    assert manager.connection_pool_kw["ssl_context"] is context

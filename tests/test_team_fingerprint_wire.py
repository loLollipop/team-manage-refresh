"""Inspect real ClientHello bytes over loopback; no external service or token."""
import socket
import ipaddress
import ssl
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from curl_cffi import CurlOpt, requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.services.chatgpt import ChatGPTService
from app.services.settings import settings_service

from app.services.team_fingerprints import (
    FINGERPRINT_PRESETS,
    CUSTOM_FINGERPRINT_SPACE,
    CUSTOM_TLS_EXTENSIONS,
    build_fingerprint_options,
    save_fingerprint_config,
)


def capture_client_hello(options):
    captured = []
    failures = []
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(4)

        def receive():
            try:
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(4)
                    data = b""
                    while len(data) < 5 or len(data) < 5 + int.from_bytes(data[3:5], "big"):
                        chunk = connection.recv(8192)
                        if not chunk:
                            raise AssertionError("Incomplete ClientHello")
                        data += chunk
                    captured.append(data)
            except Exception as error:
                failures.append(error)

        worker = threading.Thread(target=receive, daemon=True)
        worker.start()
        try:
            with requests.Session(trust_env=False, **options) as client:
                client.get(f"https://127.0.0.1:{listener.getsockname()[1]}", timeout=3)
        except requests.RequestsError:
            # The capture endpoint deliberately closes before ServerHello.
            pass
        finally:
            worker.join(timeout=5)
        if failures:
            raise failures[0]
        if not captured:
            raise AssertionError("No ClientHello reached the loopback listener")
    return captured[0]


def parse_ja3(data):
    def integer(value):
        return int.from_bytes(value, "big")

    def words(value):
        return [integer(value[i:i + 2]) for i in range(0, len(value), 2)]

    def without_grease(values):
        return [value for value in values if value & 0x0F0F != 0x0A0A]

    assert data[0] == 22 and data[5] == 1, "Expected a TLS ClientHello"
    version = integer(data[9:11])
    cursor = 11 + 32
    cursor += 1 + data[cursor]
    cipher_length = integer(data[cursor:cursor + 2])
    cursor += 2
    ciphers = without_grease(words(data[cursor:cursor + cipher_length]))
    cursor += cipher_length
    cursor += 1 + data[cursor]
    extension_length = integer(data[cursor:cursor + 2])
    cursor += 2
    end = cursor + extension_length
    extensions, groups, formats = [], [], []
    while cursor < end:
        kind = integer(data[cursor:cursor + 2])
        size = integer(data[cursor + 2:cursor + 4])
        value = data[cursor + 4:cursor + 4 + size]
        extensions.append(kind)
        if kind == 10:
            groups = without_grease(words(value[2:]))
        if kind == 11:
            formats = list(value[1:])
        cursor += 4 + size
    return version, tuple(ciphers), tuple(without_grease(extensions)), tuple(groups), tuple(formats)


class TeamFingerprintWireTests(unittest.TestCase):
    def test_generated_profiles_complete_real_tls_and_http_requests(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
        now = datetime.now(timezone.utc)
        certificate = (
            x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([
                x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
            ]), critical=False)
            .sign(key, hashes.SHA256())
        )

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(204)
                self.end_headers()

            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as directory:
            cert_path, key_path = Path(directory) / "cert.pem", Path(directory) / "key.pem"
            cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
            key_path.write_bytes(key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
            ))
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert_path, key_path)
            with HTTPServer(("127.0.0.1", 0), Handler) as server:
                server.socket = context.wrap_socket(server.socket, server_side=True)
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                try:
                    profiles = list(FINGERPRINT_PRESETS) + [
                        f"tls-v1-{rank:012x}" for rank in (0, 1, 123456789, CUSTOM_FINGERPRINT_SPACE - 1)
                    ]
                    for profile in profiles:
                        options = build_fingerprint_options(profile)
                        with self.subTest(profile=profile), requests.Session(
                            trust_env=False, **options,
                        ) as client:
                            response = client.get(
                                f"https://127.0.0.1:{server.server_port}", verify=str(cert_path), timeout=3,
                            )
                            self.assertEqual(response.status_code, 204)
                finally:
                    server.shutdown()
                    worker.join(timeout=5)

    def test_actual_ja3_is_distinct_and_stable_across_fresh_sessions(self):
        fingerprints = []
        for rank in (0, 1, 123456789, CUSTOM_FINGERPRINT_SPACE - 1):
            with self.subTest(rank=rank):
                options = build_fingerprint_options(f"tls-v1-{rank:012x}")
                first = parse_ja3(capture_client_hello(options))
                second = parse_ja3(capture_client_hello(options))
                # Numeric loopback omits SNI (extension 0) and bypasses DNS/ECH discovery.
                expected = tuple(
                    int(value) for value in options["curl_options"][CurlOpt.TLS_EXTENSION_ORDER].split("-")
                    if value != "0"
                )
                self.assertEqual(first[2], expected)
                self.assertEqual(set(first[2]), set(CUSTOM_TLS_EXTENSIONS) - {0})
                self.assertEqual(first, second)
                fingerprints.append(first)
        self.assertEqual(len(set(fingerprints)), 4)


class AccountFingerprintWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_service_sends_distinct_account_hellos_and_reuses_profile_after_restart(self):
        settings_service.clear_cache()
        with tempfile.TemporaryDirectory() as directory:
            database_url = f"sqlite+aiosqlite:///{(Path(directory) / 'wire.db').as_posix()}"
            engine = create_async_engine(database_url)
            factory = async_sessionmaker(engine)
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            async with factory() as session:
                await save_fingerprint_config(session, "random", "chrome110")

            fingerprints = []
            try:
                for email in ("owner@example.com", "other@example.com", "owner@example.com"):
                    # New engine and service exercise process-local cache/session loss.
                    await engine.dispose()
                    settings_service.clear_cache()
                    engine = create_async_engine(database_url)
                    factory = async_sessionmaker(engine)
                    service = ChatGPTService()
                    service.MAX_RETRIES = 1
                    captured = []
                    failures = []
                    with socket.socket() as listener:
                        listener.bind(("127.0.0.1", 0))
                        listener.listen(1)
                        listener.settimeout(4)

                        def receive():
                            try:
                                connection, _ = listener.accept()
                                with connection:
                                    connection.settimeout(4)
                                    data = b""
                                    while len(data) < 5 or len(data) < 5 + int.from_bytes(data[3:5], "big"):
                                        chunk = connection.recv(8192)
                                        if not chunk:
                                            raise AssertionError("Incomplete service ClientHello")
                                        data += chunk
                                    captured.append(data)
                            except Exception as error:
                                failures.append(error)

                        worker = threading.Thread(target=receive, daemon=True)
                        worker.start()
                        try:
                            async with factory() as session:
                                result = await service._make_request(
                                    "GET", f"https://127.0.0.1:{listener.getsockname()[1]}", {},
                                    db_session=session, identifier=email,
                                )
                            # Capture deliberately closes before ServerHello.
                            self.assertFalse(result["success"])
                        finally:
                            await service.close()
                            worker.join(timeout=5)
                        self.assertEqual(failures, [])
                        self.assertEqual(len(captured), 1)
                        fingerprints.append(parse_ja3(captured[0]))
                self.assertEqual(fingerprints[0], fingerprints[2])
                self.assertNotEqual(fingerprints[0], fingerprints[1])
            finally:
                await engine.dispose()
                settings_service.clear_cache()


if __name__ == "__main__":
    unittest.main()

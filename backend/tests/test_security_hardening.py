import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from fastapi.testclient import TestClient
from cryptography.fernet import Fernet

import config
config.TOKEN_ENCRYPTION_KEY = Fernet.generate_key().decode()

from main import app
from services import rag_service
from services.github_mcp import RepositoryMCP


class SecurityHardeningTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_health_and_ready_endpoints(self):
        res = self.client.get("/health")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["status"], "ok")

        res_ready = self.client.get("/ready")
        self.assertEqual(res_ready.status_code, 200)
        self.assertEqual(res_ready.json()["status"], "ready")

    def test_security_headers_present(self):
        res = self.client.get("/health")
        self.assertEqual(res.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(res.headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(res.headers.get("Referrer-Policy"), "no-referrer")
        self.assertEqual(res.headers.get("Cache-Control"), "no-store")

    def test_cors_blocks_wildcard_and_unknown_origin(self):
        res = self.client.options(
            "/health",
            headers={"Origin": "https://evil.example.com", "Access-Control-Request-Method": "GET"},
        )
        self.assertNotEqual(res.headers.get("access-control-allow-origin"), "*")
        self.assertNotEqual(res.headers.get("access-control-allow-origin"), "https://evil.example.com")

    def test_payload_size_limit(self):
        res = self.client.post(
            "/query/mcp",
            headers={"Content-Length": str(config.MAX_REQUEST_BODY_BYTES + 100)},
            content=b"x",
        )
        self.assertEqual(res.status_code, 413)

    def test_sensitive_and_binary_files_excluded_from_rag(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env").write_text("SECRET=123", encoding="utf-8")
            (root / "credentials.json").write_text('{"key": "abc"}', encoding="utf-8")
            (root / "private.pem").write_text("-----BEGIN RSA PRIVATE KEY-----", encoding="utf-8")
            (root / "binary.dat").write_bytes(b"\x00\x01\x02\x03")
            (root / "app.py").write_text("def hello():\n    return 'world'\n", encoding="utf-8")

            chunks, file_count = rag_service.chunk_repository(root)
            self.assertEqual(file_count, 1)
            self.assertEqual(len(chunks), 1)
            self.assertEqual(chunks[0]["metadata"]["file_path"], "app.py")

    def test_redact_token(self):
        self.assertEqual(
            rag_service._redact_token("error with ghp_secret123 in url", "ghp_secret123"),
            "error with [REDACTED] in url",
        )

    def test_mcp_call_limit_enforced(self):
        mcp = RepositoryMCP(None, "u1", "owner", "repo", "tok")
        mcp.tools = {"list_commits": object()}
        mcp.call_count = RepositoryMCP.MAX_TOOL_CALLS
        import asyncio
        res = asyncio.run(mcp.call("list_commits", {}))
        self.assertIn("limit reached", res["error"].lower())


if __name__ == "__main__":
    unittest.main()

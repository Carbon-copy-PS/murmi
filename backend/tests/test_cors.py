"""CORS for split hosting: the frontend (https://murmi.org) calls the API
(https://api.murmi.org) cross-origin with the host and admin cookies."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

os.environ.setdefault("POSTGRES_HOST", "")

from backend.app.main import cors_allow_origins, public_base_origins

ROOT = Path(__file__).resolve().parents[2]

# Runs in a fresh interpreter because the middleware is configured when main is imported.
PROBE = r"""
import json, sys
from fastapi.testclient import TestClient
from backend.app.main import app

client = TestClient(app, base_url="https://api.murmi.org")
out = {}

def headers(r):
    return {k.lower(): v for k, v in r.headers.items()}

for origin in sys.argv[1:]:
    pre = client.options("/api/admin/overview", headers={
        "Origin": origin,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type,x-murmi-admin",
    })
    get = client.get("/api/plans", headers={"Origin": origin}, cookies={"murmi_host": "x"})
    out[origin] = {
        "preflight_status": pre.status_code,
        "preflight": headers(pre),
        "get_status": get.status_code,
        "get": headers(get),
    }
print(json.dumps(out))
"""


def probe(cors_env: str, *origins: str, public_base_url: str = "") -> dict:
    env = {
        **os.environ,
        "CORS_ALLOW_ORIGINS": cors_env,
        "PUBLIC_BASE_URL": public_base_url,
        "MURMI_LOCAL_DEV": "",
        "POSTGRES_HOST": "",
        "OPENAI_API_KEY": "",
        "STRIPE_SECRET_KEY": "",
        "BILLING_MODE": "off",
    }
    result = subprocess.run(
        [sys.executable, "-c", PROBE, *origins],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr[-2000:])
    return json.loads(result.stdout.strip().splitlines()[-1])


class CorsOriginParsingTest(unittest.TestCase):
    def test_empty_means_same_origin_only(self):
        self.assertEqual(cors_allow_origins("", public_base_url="", public=False), [])
        self.assertEqual(cors_allow_origins(" , ", public_base_url="", public=False), [])

    def test_exact_origins_are_normalised(self):
        self.assertEqual(
            cors_allow_origins(" https://murmi.org/ , https://WWW.murmi.org,https://murmi.org",
                               public_base_url="", public=False),
            ["https://murmi.org", "https://www.murmi.org"],
        )
        self.assertEqual(cors_allow_origins("http://localhost:5173", public_base_url="", public=False),
                         ["http://localhost:5173"])

    def test_wildcards_and_non_origins_are_refused(self):
        for bad in ("*", "null", "https://*.murmi.org", "murmi.org", "https://murmi.org/app",
                    "ftp://murmi.org", "https://murmi.org?x=1", "https://user@murmi.org"):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                cors_allow_origins(bad, public_base_url="", public=False)

    def test_public_base_url_origin_is_always_allowed(self):
        self.assertEqual(public_base_origins("https://murmi.org"),
                         ["https://murmi.org", "https://www.murmi.org"])
        self.assertEqual(public_base_origins("https://murmi.org/dashboard/"),
                         ["https://murmi.org", "https://www.murmi.org"])
        self.assertEqual(public_base_origins("https://app.murmi.org"), ["https://app.murmi.org"])
        self.assertEqual(public_base_origins("https://www.murmi.org"), ["https://www.murmi.org"])
        self.assertEqual(public_base_origins("http://localhost:5173"), ["http://localhost:5173"])
        self.assertEqual(public_base_origins(""), [])
        self.assertEqual(public_base_origins("murmi.org"), [])  # not an origin: warned, skipped
        self.assertEqual(
            cors_allow_origins("https://www.murmi.org,https://staging.murmi.org",
                               public_base_url="https://murmi.org", public=True),
            ["https://murmi.org", "https://www.murmi.org", "https://staging.murmi.org"],
        )

    def test_plain_http_entry_refused_on_public_deployment(self):
        with self.assertRaises(RuntimeError):
            cors_allow_origins("http://murmi.org", public_base_url="https://murmi.org", public=True)
        self.assertEqual(cors_allow_origins("http://localhost:5173", public_base_url="", public=True),
                         ["http://localhost:5173"])
        self.assertEqual(cors_allow_origins("http://murmi.test", public_base_url="", public=False),
                         ["http://murmi.test"])


class CorsBehaviourTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.configured = probe(
            "https://murmi.org,https://www.murmi.org",
            "https://murmi.org", "https://evil.example",
        )
        cls.default = probe("", "https://murmi.org")
        # I1: CORS_ALLOW_ORIGINS forgotten on EC2; PUBLIC_BASE_URL alone keeps murmi.org working.
        cls.base_only = probe("", "https://murmi.org", "https://www.murmi.org", "https://evil.example",
                              public_base_url="https://murmi.org")

    def test_allowed_origin_gets_credentialed_cors(self):
        result = self.configured["https://murmi.org"]
        self.assertEqual(result["get_status"], 200)
        self.assertEqual(result["get"].get("access-control-allow-origin"), "https://murmi.org")
        self.assertEqual(result["get"].get("access-control-allow-credentials"), "true")
        self.assertIn("origin", result["get"].get("vary", "").lower())

    def test_allowed_origin_preflight_allows_admin_header(self):
        result = self.configured["https://murmi.org"]
        self.assertEqual(result["preflight_status"], 200)
        pre = result["preflight"]
        self.assertEqual(pre.get("access-control-allow-origin"), "https://murmi.org")
        self.assertEqual(pre.get("access-control-allow-credentials"), "true")
        allowed = pre.get("access-control-allow-headers", "").lower()
        self.assertIn("x-murmi-admin", allowed)
        self.assertIn("content-type", allowed)
        self.assertIn("POST", pre.get("access-control-allow-methods", ""))

    def test_disallowed_origin_gets_no_cors(self):
        result = self.configured["https://evil.example"]
        self.assertEqual(result["preflight_status"], 400)
        self.assertNotIn("access-control-allow-origin", result["preflight"])
        # Starlette always adds Allow-Credentials to simple responses; without a matching
        # Allow-Origin the browser still refuses to expose the response to that page.
        self.assertNotIn("access-control-allow-origin", result["get"])

    def test_default_is_same_origin_only(self):
        result = self.default["https://murmi.org"]
        self.assertEqual(result["get_status"], 200)
        self.assertNotIn("access-control-allow-origin", result["get"])
        self.assertNotIn("access-control-allow-origin", result["preflight"])

    def test_public_base_url_alone_allows_the_frontend_and_its_www(self):
        for origin in ("https://murmi.org", "https://www.murmi.org"):
            with self.subTest(origin=origin):
                result = self.base_only[origin]
                self.assertEqual(result["get"].get("access-control-allow-origin"), origin)
                self.assertEqual(result["get"].get("access-control-allow-credentials"), "true")
                self.assertEqual(result["preflight_status"], 200)
        evil = self.base_only["https://evil.example"]
        self.assertEqual(evil["preflight_status"], 400)
        self.assertNotIn("access-control-allow-origin", evil["get"])


if __name__ == "__main__":
    unittest.main()

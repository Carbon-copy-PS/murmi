import unittest
from unittest import mock

from fastapi.testclient import TestClient

from backend.app import main as app_main


class SpaFallbackTests(unittest.TestCase):
    def test_unknown_api_path_is_404_not_html(self):
        if not app_main.FRONTEND_DIST.is_dir():
            self.skipTest("frontend/dist not built")
        client = TestClient(app_main.app)
        for path in ("/api/does-not-exist", "/api", "/ws/nothing/here"):
            response = client.get(path)
            self.assertEqual(response.status_code, 404, path)
            self.assertNotIn("text/html", response.headers.get("content-type", ""), path)

    def test_app_routes_still_serve_index(self):
        if not app_main.FRONTEND_DIST.is_dir():
            self.skipTest("frontend/dist not built")
        response = TestClient(app_main.app).get("/pricing")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.headers.get("content-type", ""))


if __name__ == "__main__":
    unittest.main()

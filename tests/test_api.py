"""API tests; skipped cleanly when FastAPI is not installed."""
import os
import unittest

try:
    from fastapi.testclient import TestClient
    from app.main import app, service
    HAS_FASTAPI = True
except ImportError:
    HAS_FASTAPI = False


@unittest.skipUnless(HAS_FASTAPI, "fastapi not installed")
class TestAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def test_health_index_ask_review_flow(self):
        health = self.client.get("/api/health")
        self.assertEqual(health.status_code, 200)
        body = health.json()
        self.assertIn(body["store"], ("sqlite", "postgresql", "memory"))
        self.assertIn(body["cache"], ("memory", "redis"))
        # Health must not leak absolute server paths.
        self.assertNotIn(os.path.expanduser("~"), str(body))

        idx = self.client.post("/api/index", json={"path": "sample_repo"})
        self.assertEqual(idx.status_code, 200)
        self.assertGreater(idx.json()["chunks"], 0)
        self.assertEqual(idx.json()["path"], "sample_repo")
        ans = self.client.post(
            "/api/ask", json={"question": "how is the password hashed"})
        self.assertEqual(ans.status_code, 200)
        self.assertTrue(ans.json()["verified"])
        rev = self.client.post("/api/review", json={
            "diff": "+++ b/x.py\n@@ -1 +1,2 @@\n"
                    "+password = 'demo-password-value'\n"})
        self.assertEqual(rev.status_code, 200)
        self.assertTrue(rev.json()["findings"])

    def test_index_outside_root_and_bad_payloads_rejected(self):
        self.assertEqual(
            self.client.post("/api/index",
                             json={"path": "../.."}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/index",
                             json={"path": "/etc"}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/ask",
                             json={"question": ""}).status_code, 422)
        self.assertEqual(
            self.client.post("/api/ask", json={
                "question": "x" * 2001}).status_code, 422)
        self.assertEqual(
            self.client.post("/api/review",
                             json={"diff": ""}).status_code, 422)

    def test_api_key_required_when_configured(self):
        old = service.config.app_api_key
        service.config.app_api_key = "test-app-key"
        try:
            self.assertEqual(
                self.client.post("/api/ask",
                                 json={"question": "hi"}).status_code, 401)
            self.assertEqual(
                self.client.post(
                    "/api/ask", json={"question": "hi"},
                    headers={"X-API-Key": "wrong"}).status_code, 401)
            self.assertEqual(
                self.client.post(
                    "/api/ask", json={"question": "hi"},
                    headers={"X-API-Key": "test-app-key"}).status_code, 200)
            # Health stays public.
            self.assertEqual(
                self.client.get("/api/health").status_code, 200)
        finally:
            service.config.app_api_key = old

    def test_public_demo_restricts_index_and_caps_review(self):
        old = service.config.public_demo
        service.config.public_demo = True
        try:
            self.assertEqual(
                self.client.post("/api/index",
                                 json={"path": "app"}).status_code, 403)
            self.assertEqual(
                self.client.post("/api/index",
                                 json={"path": "/etc"}).status_code, 403)
            self.assertEqual(
                self.client.post("/api/index",
                                 json={"path": "sample_repo"}).status_code,
                200)
            self.assertEqual(
                self.client.post(
                    "/api/review",
                    json={"diff": "+" + "x" * 20_001}).status_code, 413)
            health = self.client.get("/api/health").json()
            self.assertTrue(health["public_demo"])
        finally:
            service.config.public_demo = old

    def test_public_demo_ask_auto_indexes_sample(self):
        old = service.config.public_demo
        service.config.public_demo = True
        try:
            service.store.replace_all([])
            ans = self.client.post(
                "/api/ask",
                json={"question": "how is the password hashed"})
            self.assertEqual(ans.status_code, 200)
            self.assertTrue(ans.json()["verified"])
            self.assertGreater(
                self.client.get("/api/health").json()["chunks"], 0)
        finally:
            service.config.public_demo = old

    def test_workspace_file_and_evaluator(self):
        self.client.post("/api/index", json={"path": "sample_repo"})
        workspace = self.client.get("/api/workspace")
        self.assertEqual(workspace.status_code, 200)
        names = [f["file"] for f in workspace.json()["files"]]
        self.assertIn("shop/cart.py", names)
        code = self.client.get("/api/file", params={"path": "shop/cart.py"})
        self.assertEqual(code.status_code, 200)
        self.assertIn("apply_discount", "\n".join(code.json()["lines"]))
        # Traversal and unindexed files are refused.
        for bad in ("../app/main.py", "/etc/passwd", "app/main.py",
                    "shop/missing.py"):
            self.assertEqual(
                self.client.get("/api/file",
                                params={"path": bad}).status_code, 400)
        result = self.client.post("/api/evaluate")
        self.assertEqual(result.status_code, 200)
        body = result.json()
        self.assertEqual(body["dataset_size"], 30)
        self.assertEqual(body["passed"] + len(body["failures"]), 30)
        ans = self.client.post("/api/ask", json={
            "question": "How does apply_discount handle SAVE10?"})
        self.assertTrue(ans.json()["trace"])
        self.assertEqual(ans.json()["trace"][0]["actor"], "Planner")

    def test_home_and_static_frontend_load(self):
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn("Codebase AI", home.text)
        self.assertEqual(self.client.get("/static/app.js").status_code, 200)
        self.assertEqual(
            self.client.get("/static/styles.css").status_code, 200)


if __name__ == "__main__":
    unittest.main()

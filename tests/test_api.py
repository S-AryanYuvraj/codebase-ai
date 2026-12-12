"""API tests; skipped cleanly when FastAPI is not installed."""
import os
import unittest

try:
    from fastapi.testclient import TestClient
    from app.main import app
    HAS_FASTAPI = True
except ImportError:
    HAS_FASTAPI = False


@unittest.skipUnless(HAS_FASTAPI, "fastapi not installed")
class TestAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        os.chdir(os.path.join(os.path.dirname(__file__), ".."))

    def test_health_index_ask_review_flow(self):
        self.assertEqual(self.client.get("/api/health").status_code, 200)
        idx = self.client.post("/api/index", json={"path": "sample_repo"})
        self.assertEqual(idx.status_code, 200)
        self.assertGreater(idx.json()["chunks"], 0)
        ans = self.client.post(
            "/api/ask", json={"question": "how is the password hashed"})
        self.assertEqual(ans.status_code, 200)
        self.assertTrue(ans.json()["verified"])
        rev = self.client.post("/api/review", json={
            "diff": "+++ b/x.py\n@@ -1 +1,2 @@\n+password = 'hunter2secret'\n"})
        self.assertEqual(rev.status_code, 200)
        self.assertTrue(rev.json()["findings"])


if __name__ == "__main__":
    unittest.main()

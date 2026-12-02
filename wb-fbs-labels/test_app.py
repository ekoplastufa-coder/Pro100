import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import HTTPServer

from app import Handler


class HealthTest(unittest.TestCase):
    def setUp(self):
        self.srv = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()

    def test_health(self):
        r = urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health")
        self.assertEqual(r.status, 200)
        self.assertEqual(json.load(r)["status"], "ok")

    def test_unknown_404(self):
        with self.assertRaises(urllib.error.HTTPError) as c:
            urllib.request.urlopen(f"http://127.0.0.1:{self.port}/x")
        self.assertEqual(c.exception.code, 404)


if __name__ == "__main__":
    unittest.main()

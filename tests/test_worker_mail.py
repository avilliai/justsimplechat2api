import asyncio
import unittest
from unittest.mock import MagicMock, patch

from app.worker_mail import WorkerMailService, parse_email_domains


class TestWorkerMailService(unittest.TestCase):
    def test_parse_email_domains(self):
        self.assertEqual(
            parse_email_domains("a.com, b.com, a.com", "fallback.com"),
            ["a.com", "b.com"],
        )
        self.assertEqual(parse_email_domains('["x.io", "y.io"]'), ["x.io", "y.io"])
        self.assertEqual(parse_email_domains("", "only.com"), ["only.com"])

    def test_random_and_cooldown_and_recovery(self):
        svc = WorkerMailService()
        env = {
            "WORKER_DOMAIN": "mail.example.workers.dev",
            "EMAIL_DOMAINS": "a.com,b.com,c.com",
            "ADMIN_PASSWORD": "secret",
        }
        with patch.dict("os.environ", env, clear=False):
            self.assertTrue(svc.is_configured())
            self.assertTrue(svc.can_recover("foo@b.com"))
            self.assertFalse(svc.can_recover("foo@other.com"))

            svc.mark_domain_bad("a.com", "test")
            svc.mark_domain_bad("b.com", "test")
            self.assertEqual(svc.pick_domain("random"), "c.com")
            self.assertEqual(svc.pick_domain("a.com"), "a.com")

            r_addr = MagicMock(status_code=200)
            r_addr.json.return_value = {"results": [{"id": 77, "name": "foo@b.com"}]}
            r_jwt = MagicMock(status_code=200)
            r_jwt.json.return_value = {"jwt": "jwt-77"}

            with patch("app.worker_mail.requests.get", side_effect=[r_addr, r_jwt]):
                jwt = asyncio.run(svc.recover_jwt("foo@b.com"))
                self.assertEqual(jwt, "jwt-77")


if __name__ == "__main__":
    unittest.main()

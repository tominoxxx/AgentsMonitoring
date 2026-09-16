"""Audit 2026-09-08: the dashboard must not depend on a third-party script and must refuse to
listen off-loopback without auth."""
import base64, hashlib, os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from agentsmon import dashboard  # noqa: E402


class Hardening(unittest.TestCase):
    def test_page_loads_tailwind_from_the_package_not_a_cdn(self):
        self.assertIn('src="/static/tailwind.js"', dashboard.PAGE)
        self.assertNotIn("cdn.tailwindcss.com", dashboard.PAGE)
        self.assertGreater(len(dashboard._STATIC_TAILWIND), 100_000)
        self.assertTrue(dashboard._STATIC_TAILWIND.lstrip().startswith(b"(()=>") or b"tailwind" in dashboard._STATIC_TAILWIND[:2000].lower())

    def test_off_loopback_without_auth_refuses_to_start(self):
        with self.assertRaises(SystemExit):
            dashboard.require_auth_or_die("100.75.92.58", {"dashboard": {}})
        with self.assertRaises(SystemExit):
            dashboard.require_auth_or_die("0.0.0.0", {"dashboard": {"auth": {"user": "x"}}})

    def test_loopback_or_configured_auth_is_fine(self):
        dashboard.require_auth_or_die("127.0.0.1", {"dashboard": {}})
        dashboard.require_auth_or_die("100.75.92.58", {"dashboard": {"auth": {"user": "lana", "pwhash": "ab" * 32}}})


if __name__ == "__main__":
    unittest.main()


class PasswordHashTests(unittest.TestCase):
    """A dashboard password is a human-chosen secret sitting in a readable config file.

    It was stored as a bare unsalted SHA-256: one fast hash, so reading config.json — from a
    backup, a snapshot, a stray `cat` — recovers the password offline against a wordlist.
    """

    def test_new_hashes_are_salted_and_never_repeat(self):
        a = dashboard.password_hash("correct horse")
        b = dashboard.password_hash("correct horse")
        self.assertTrue(a.startswith("scrypt$"))
        self.assertNotEqual(a, b)          # distinct salts → precomputation is useless
        self.assertTrue(dashboard.password_matches("correct horse", a))
        self.assertTrue(dashboard.password_matches("correct horse", b))

    def test_wrong_password_is_rejected(self):
        stored = dashboard.password_hash("correct horse")
        self.assertFalse(dashboard.password_matches("battery staple", stored))

    def test_legacy_unsalted_hashes_still_verify(self):
        # Upgrading must not lock anyone out of their own dashboard.
        legacy = hashlib.sha256("correct horse".encode("utf-8")).hexdigest()
        self.assertTrue(dashboard.password_matches("correct horse", legacy))
        self.assertFalse(dashboard.password_matches("battery staple", legacy))

    def test_malformed_stored_values_are_not_a_free_pass(self):
        for junk in ("", "scrypt$", "scrypt$zz$zz", "scrypt$aabb", None):
            with self.subTest(junk=junk):
                self.assertFalse(dashboard.password_matches("anything", junk))

    def test_basic_auth_accepts_both_formats(self):
        for stored in (dashboard.password_hash("pw"),
                       hashlib.sha256(b"pw").hexdigest()):
            header = "Basic " + base64.b64encode(b"lana:pw").decode()
            self.assertTrue(dashboard._auth_ok(header, "lana", stored))
            bad = "Basic " + base64.b64encode(b"lana:nope").decode()
            self.assertFalse(dashboard._auth_ok(bad, "lana", stored))

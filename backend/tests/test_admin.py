"""Admin sign-in (email + password, signed cookie, CSRF header, throttle, revocation),
the Bearer ADMIN_TOKEN fallback, and the read-only dashboard endpoints."""

import os

os.environ["POSTGRES_HOST"] = ""

import asyncio
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import httpx

from fastapi.testclient import TestClient

from backend.app import admin_auth, billing
from backend.app.accounts import EventPass, accounts, hash_password
from backend.app.main import app, startup_safety_checks
from backend.tests.test_stripe_billing import StripeBillingBase

EMAIL = "Admin@Murmi.test"
PASSWORD = "test-admin-password-0123456789"
CSRF = {"X-Murmi-Admin": "1"}
GOOD_TOKEN = "0123456789abcdefghijklmnopqrstuvwxyz"
SECRET_KEYS = ("password", "hash", "token", "secret")


def _walk_keys(value, path=""):
    if isinstance(value, dict):
        for key, item in value.items():
            yield f"{path}.{key}", key
            yield from _walk_keys(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _walk_keys(item, f"{path}[{index}]")


class AdminBase(StripeBillingBase):
    env = {"ADMIN_EMAIL": EMAIL, "ADMIN_PASSWORD": PASSWORD, "ADMIN_TOKEN": "", "ADMIN_PASSWORD_HASH": ""}

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, self.env)
        env.start()
        self.addCleanup(env.stop)
        admin_auth.reset_state()
        self.addCleanup(admin_auth.reset_state)
        # A local deployment over http: the cookie is not Secure, so httpx sends it.
        # (StripeBillingBase's PUBLIC_BASE_URL is a public https host.)
        self.public = mock.patch("backend.app.main.is_public_deployment", return_value=False)
        self.public_mock = self.public.start()
        self.addCleanup(self.public.stop)
        self.admin = TestClient(app, base_url="http://localhost")

    def login(self, email=EMAIL, password=PASSWORD, client=None):
        return (client or self.admin).post("/api/admin/login", json={"email": email, "password": password})

    def assert_no_secrets(self, payload):
        for path, key in _walk_keys(payload):
            self.assertFalse(any(word in key.lower() for word in SECRET_KEYS), path)
        text = str(payload)
        for host in accounts.hosts.values():
            self.assertNotIn(host.password_hash, text)
        self.assertNotIn(PASSWORD, text)


class AdminLoginTests(AdminBase):
    def test_login_sets_strict_httponly_cookie_and_me_works(self):
        self.assertEqual(self.admin.get("/api/admin/me").status_code, 401)
        r = self.login(email="  admin@MURMI.test ")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["email"], "admin@murmi.test")
        cookie = r.headers["set-cookie"]
        self.assertIn("murmi_admin=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=strict", cookie)
        self.assertIn("Path=/api/admin", cookie)
        self.assertIn("Max-Age=28800", cookie)
        self.assertNotIn("Secure", cookie)
        me = self.admin.get("/api/admin/me")
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["email"], "admin@murmi.test")
        self.assertEqual(me.json()["via"], "cookie")
        self.assertIn("devTools", me.json())

    def test_cookie_is_secure_off_localhost(self):
        r = self.login(client=TestClient(app, base_url="https://admin.murmi.example"))
        self.assertEqual(r.status_code, 200)
        self.assertIn("Secure", r.headers["set-cookie"])

    def test_failures_are_generic_and_never_log_the_password(self):
        with self.assertLogs("backend.app.admin_auth", level="WARNING") as logs:
            wrong_password = self.login(password="nope-" + PASSWORD)
            wrong_email = self.login(email="someone@murmi.test")
            empty = self.login(email="", password="")
        for r in (wrong_password, wrong_email, empty):
            self.assertEqual(r.status_code, 401)
            self.assertEqual(r.json(), {"detail": {"code": "admin_unauthorized"}})
            self.assertNotIn("set-cookie", r.headers)
        joined = "\n".join(logs.output)
        self.assertIn("Admin sign-in failed", joined)
        self.assertNotIn(PASSWORD, joined)
        self.assertNotIn("nope-", joined)

    def test_throttle_after_five_failures_per_ip(self):
        for _ in range(5):
            self.assertEqual(self.login(password="wrong").status_code, 401)
        r = self.login()  # even the right password is refused while throttled
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.json()["detail"]["code"], "too_many_attempts")
        # The window slides: 15 minutes later the right password works again.
        real = admin_auth.state.clock
        admin_auth.state.clock = lambda: real() + 15 * 60 + 1
        self.assertEqual(self.login().status_code, 200)

    def test_success_clears_earlier_failures(self):
        for _ in range(4):
            self.login(password="wrong")
        self.assertEqual(self.login().status_code, 200)
        for _ in range(4):
            self.assertEqual(self.login(password="wrong").status_code, 401)
        self.assertEqual(self.login().status_code, 200)

    def test_cookie_grants_admin_routes_and_post_needs_csrf_header(self):
        self.login()
        self.assertEqual(self.admin.get("/api/admin/nonprofit").status_code, 200)
        self.assertEqual(self.admin.get("/api/admin/overview").status_code, 200)
        body = {"approve": True, "note": ""}
        r = self.admin.post("/api/admin/nonprofit/missing/decision", json=body)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["detail"]["code"], "admin_csrf")
        r = self.admin.post("/api/admin/nonprofit/missing/decision", json=body,
                            headers={"X-Murmi-Admin": "yes"})
        self.assertEqual(r.status_code, 403)
        r = self.admin.post("/api/admin/nonprofit/missing/decision", json=body, headers=CSRF)
        self.assertEqual(r.status_code, 404)  # past the admin check
        self.assertEqual(r.json()["detail"]["code"], "not_found")

    def test_logout_revokes_outstanding_cookies(self):
        self.login()
        old = self.admin.cookies.get("murmi_admin")
        other = TestClient(app, base_url="http://localhost")
        self.login(client=other)
        self.assertEqual(self.admin.post("/api/admin/logout").status_code, 403)  # CSRF header
        r = self.admin.post("/api/admin/logout", headers=CSRF)
        self.assertEqual(r.status_code, 200)
        self.assertIn("murmi_admin=", r.headers["set-cookie"])
        self.assertEqual(self.admin.get("/api/admin/me").status_code, 401)
        # The old cookie replayed, and a second browser's cookie, are both dead now.
        replay = TestClient(app, base_url="http://localhost")
        replay.cookies.set("murmi_admin", old, domain="localhost", path="/api/admin")
        self.assertEqual(replay.get("/api/admin/me").status_code, 401)
        self.assertEqual(other.get("/api/admin/me").status_code, 401)
        # Signing in again works straight away.
        self.assertEqual(self.login().status_code, 200)
        self.assertEqual(self.admin.get("/api/admin/me").status_code, 200)

    def test_changed_password_or_email_invalidates_cookies(self):
        self.login()
        self.assertEqual(self.admin.get("/api/admin/me").status_code, 200)
        with mock.patch.dict(os.environ, {"ADMIN_PASSWORD": PASSWORD + "-rotated"}):
            self.assertEqual(self.admin.get("/api/admin/me").status_code, 401)
        self.assertEqual(self.admin.get("/api/admin/me").status_code, 200)
        with mock.patch.dict(os.environ, {"ADMIN_EMAIL": "ops@murmi.test"}):
            self.assertEqual(self.admin.get("/api/admin/me").status_code, 401)

    def test_expired_and_forged_cookies_are_refused(self):
        stale = admin_auth.make_cookie(admin_auth._now_ms() - 8 * 3600 * 1000 - 1000)
        self.assertFalse(admin_auth.cookie_valid(stale))
        good = admin_auth.make_cookie()
        self.assertTrue(admin_auth.cookie_valid(good))
        self.assertFalse(admin_auth.cookie_valid(good[:-1] + ("0" if good[-1] != "0" else "1")))
        with mock.patch.dict(os.environ, {"HOST_AUTH_SECRET": "another-secret-value-entirely"}):
            self.assertFalse(admin_auth.cookie_valid(good))
        # A host (organiser) cookie is not an admin cookie.
        host_cookie = accounts.cookie_for("h1")
        self.assertFalse(admin_auth.cookie_valid(host_cookie))

    def test_password_hash_is_preferred_over_plaintext(self):
        other = "hashed-admin-password-abcdef"
        with mock.patch.dict(os.environ, {"ADMIN_PASSWORD_HASH": hash_password(other)}):
            self.assertEqual(self.login().status_code, 401)  # plaintext ignored
            self.assertEqual(self.login(password=other).status_code, 200)
            self.assertEqual(self.admin.get("/api/admin/me").status_code, 200)

    def test_bearer_admin_token_still_works_when_set(self):
        self.assertEqual(self.client.get("/api/admin/nonprofit",
                                         headers={"Authorization": "Bearer "}).status_code, 401)
        with mock.patch.dict(os.environ, {"ADMIN_TOKEN": "admin-secret"}):
            r = self.client.post("/api/admin/nonprofit/missing/decision", json={"approve": True},
                                 headers={"Authorization": "Bearer admin-secret"})
            self.assertEqual(r.status_code, 404)  # no CSRF header needed for Bearer
            me = self.client.get("/api/admin/me", headers={"Authorization": "Bearer admin-secret"})
            self.assertEqual(me.json()["via"], "token")
            self.assertEqual(self.client.get("/api/admin/overview",
                                             headers={"Authorization": "Bearer wrong"}).status_code, 401)

    def test_token_only_configuration_has_no_login(self):
        with mock.patch.dict(os.environ, {"ADMIN_EMAIL": "", "ADMIN_TOKEN": "admin-secret"}):
            self.assertEqual(self.login().status_code, 401)
            self.assertEqual(self.client.get("/api/admin/overview",
                                             headers={"Authorization": "Bearer admin-secret"}).status_code, 200)

    def test_everything_404_when_nothing_is_configured(self):
        with mock.patch.dict(os.environ, {"ADMIN_EMAIL": "", "ADMIN_PASSWORD": "", "ADMIN_TOKEN": ""}):
            for method, path in (("post", "/api/admin/login"), ("post", "/api/admin/logout"),
                                 ("get", "/api/admin/me"), ("get", "/api/admin/overview"),
                                 ("get", "/api/admin/accounts"), ("get", "/api/admin/accounts/x"),
                                 ("get", "/api/admin/nonprofit"), ("post", "/api/admin/debit")):
                kwargs = {"json": {"email": EMAIL, "password": PASSWORD}} if method == "post" else {}
                r = getattr(self.admin, method)(path, **kwargs)
                self.assertEqual(r.status_code, 404, path)
        # An email without any password is not a usable configuration either.
        with mock.patch.dict(os.environ, {"ADMIN_PASSWORD": "", "ADMIN_TOKEN": ""}):
            self.assertEqual(self.login().status_code, 404)


class AdminSecurityReviewTests(AdminBase):
    """Fixes from the security review: throttle race, global slowdown, IPv6 keys, Bearer
    throttle, Secure decided by configuration, debit off in production, malformed input."""

    def _gather_logins(self, count, password="wrong", client_ip="203.0.113.7"):
        async def run():
            transport = httpx.ASGITransport(app=app, client=(client_ip, 4321))
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                return await asyncio.gather(*(
                    client.post("/api/admin/login", json={"email": EMAIL, "password": password})
                    for _ in range(count)
                ))
        return [r.status_code for r in asyncio.run(run())]

    def test_concurrent_bad_logins_hit_the_throttle(self):
        for hashed in (False, True):
            admin_auth.reset_state()
            env = {"ADMIN_PASSWORD_HASH": hash_password(PASSWORD)} if hashed else {}
            with mock.patch.dict(os.environ, env):
                codes = self._gather_logins(20)
            self.assertEqual(codes.count(401), admin_auth.ADMIN_LOGIN_FAILURES_MAX, (hashed, codes))
            self.assertEqual(codes.count(429), 20 - admin_auth.ADMIN_LOGIN_FAILURES_MAX, (hashed, codes))
            # Still locked for the right password from that address.
            self.assertEqual(self._gather_logins(1, password=PASSWORD), [429])

    def test_ipv6_addresses_share_a_slash_64(self):
        key = admin_auth.throttle_key
        self.assertEqual(key("2001:db8:1:2::1"), key("2001:db8:1:2:ffff:ffff:ffff:ffff"))
        self.assertNotEqual(key("2001:db8:1:2::1"), key("2001:db8:1:3::1"))
        self.assertEqual(key("2001:db8:1:2::1"), "2001:db8:1:2::/64")
        self.assertEqual(key("203.0.113.7"), "203.0.113.7")
        self.assertEqual(key("::ffff:203.0.113.7"), "203.0.113.7")
        self.assertEqual(key("testclient"), "testclient")
        codes = []
        for suffix in range(6):  # rotating inside one /64 does not escape the limit
            codes += self._gather_logins(1, client_ip=f"2001:db8:1:2::{suffix + 1}")
        self.assertEqual(codes, [401] * 5 + [429])

    def test_global_failure_cap_slows_but_never_locks_out(self):
        with mock.patch.multiple(admin_auth, ADMIN_GLOBAL_FAILURES_MAX=3, ADMIN_GLOBAL_SLOW_SECONDS=0.25,
                                 ADMIN_GLOBAL_MAX_WAIT_SECONDS=0.6):
            for i in range(3):
                self.assertEqual(self._gather_logins(1, client_ip=f"198.51.100.{i + 1}"), [401])
            # A fresh address with the right password still gets in, only slower.
            started = time.monotonic()
            codes = self._gather_logins(1, password=PASSWORD, client_ip="198.51.100.50")
            self.assertEqual(codes, [200])
            # Queue several at once: some wait, those past the maximum wait get 429.
            admin_auth.state.next_slow_slot = 0.0
            codes = []

            async def burst():
                async def one(i):
                    transport = httpx.ASGITransport(app=app, client=(f"192.0.2.{i + 1}", 1))
                    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
                        return (await c.post("/api/admin/login", json={"email": EMAIL, "password": "x"})).status_code
                return await asyncio.gather(*(one(i) for i in range(6)))
            started = time.monotonic()
            codes = asyncio.run(burst())
            self.assertIn(429, codes)
            self.assertIn(401, codes)
            self.assertGreaterEqual(time.monotonic() - started, 0.2)
            # Bearer (break-glass) is never slowed by the global cap.
            with mock.patch.dict(os.environ, {"ADMIN_TOKEN": "b" * 40}):
                started = time.monotonic()
                r = self.client.get("/api/admin/me", headers={"Authorization": "Bearer " + "b" * 40})
                self.assertEqual(r.status_code, 200)
                self.assertLess(time.monotonic() - started, 0.2)

    def test_throttle_table_is_bounded_and_pruned_incrementally(self):
        state = admin_auth.state
        cap = admin_auth.ADMIN_THROTTLE_MAX_KEYS
        now = state.clock()
        for i in range(cap + 5_000):
            admin_auth._note_failure(f"k{i}", now, global_count=False)
        self.assertEqual(len(state.failures), cap)  # oldest-first eviction
        self.assertNotIn("k0", state.failures)
        self.assertIn(f"k{cap + 4_999}", state.failures)
        # Inside the window, each check examines one entry, however many keys there are.
        state.prune_steps = 0
        for _ in range(100):
            admin_auth._recent_failures("new-key", now + 1)
        self.assertLessEqual(state.prune_steps, 100)
        # Once the window has passed, one call drops the expired keys, then it is cheap again.
        later = now + admin_auth.ADMIN_LOGIN_FAILURE_WINDOW_SECONDS + 1
        admin_auth._note_failure("fresh", later, global_count=False)
        state.prune_steps = 0
        self.assertEqual(admin_auth._recent_failures("fresh", later), 1)
        self.assertEqual(list(state.failures), ["fresh"])
        self.assertLessEqual(state.prune_steps, cap + 1)
        state.prune_steps = 0
        admin_auth._recent_failures("fresh", later)
        self.assertEqual(state.prune_steps, 1)
        # A key holds at most the limit's worth of timestamps.
        for _ in range(50):
            admin_auth._note_failure("busy", later)
        self.assertEqual(len(state.failures["busy"]), admin_auth.ADMIN_LOGIN_FAILURES_MAX)

    def test_failed_logins_never_block_bearer(self):
        with mock.patch.dict(os.environ, {"ADMIN_TOKEN": GOOD_TOKEN}):
            for _ in range(5):
                self.login(client=self.client, password="wrong")
            self.assertEqual(self.login(client=self.client).status_code, 429)
            r = self.client.get("/api/admin/me", headers={"Authorization": f"Bearer {GOOD_TOKEN}"})
            self.assertEqual(r.status_code, 200)

    def test_bearer_failures_are_throttled_per_address(self):
        token = "t" * 40
        with mock.patch.dict(os.environ, {"ADMIN_TOKEN": token}):
            for _ in range(5):
                r = self.client.get("/api/admin/overview", headers={"Authorization": "Bearer nope"})
                self.assertEqual(r.status_code, 401)
            r = self.client.get("/api/admin/overview", headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(r.status_code, 429)
            admin_auth.state.failures.clear()
            r = self.client.get("/api/admin/overview", headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(r.status_code, 200)

    def test_cookie_secure_follows_deployment_not_host_header(self):
        self.public_mock.return_value = True
        behind_proxy = TestClient(app, base_url="http://127.0.0.1:8000")  # proxy rewrote Host
        r = self.login(client=behind_proxy)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Secure", r.headers["set-cookie"])
        self.public_mock.return_value = False
        r = self.login(client=TestClient(app, base_url="http://murmi.example"))
        self.assertNotIn("Secure", r.headers["set-cookie"])
        r = self.login(client=TestClient(app, base_url="https://127.0.0.1"))
        self.assertIn("Secure", r.headers["set-cookie"])

    def test_debit_is_404_on_a_public_deployment(self):
        self.login()
        host_id = self.signup()
        self.public_mock.return_value = True
        r = self.admin.post("/api/admin/debit", json={"hostId": host_id, "seconds": 60}, headers=CSRF)
        self.assertEqual(r.status_code, 404)
        self.assertFalse(self.admin.get("/api/admin/me").json()["devTools"])
        self.public_mock.return_value = False
        r = self.admin.post("/api/admin/debit", json={"hostId": host_id, "seconds": 60}, headers=CSRF)
        self.assertEqual(r.status_code, 200, r.text)

    def test_malformed_input_is_refused_cleanly(self):
        for value in ("v1.\u00b2.x", "v1.99999999999999999999.x", "v1..x", "v2.1.x"):
            client = TestClient(app, base_url="http://localhost")
            client.cookies.set("murmi_admin", value, domain="localhost", path="/api/admin")
            self.assertEqual(client.get("/api/admin/me").status_code, 401, value)
        self.assertFalse(admin_auth.cookie_valid("v1.\u00b2.x"))
        r = self.login(password="p" * 1025)
        self.assertEqual(r.status_code, 422)


class AdminDashboardTests(AdminBase):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.login().status_code, 200)

    def seed(self):
        paying = self.signup("payer@example.com")
        self.subscribe("community")
        trial = self.signup("trial@example.com", client=TestClient(app))
        unverified = self.signup("new@example.com", verify=False, client=TestClient(app))
        now = datetime.now(timezone.utc)
        accounts.passes[trial] = [EventPass(
            id="pass_1", host_id=trial, stripe_payment_intent_id="pi_1",
            purchased_at=now, expires_at=now + timedelta(days=30), seconds_total=180 * 60,
        )]
        accounts.subscription(paying).seconds_used = 600
        return paying, trial, unverified

    def test_overview_counts_and_shape(self):
        paying, trial, _ = self.seed()
        r = self.admin.get("/api/admin/overview")
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual(data["accounts"]["total"], 3)
        self.assertEqual(data["accounts"]["verified"], 2)
        self.assertEqual(data["accounts"]["byPlan"]["community"], 1)
        self.assertEqual(data["accounts"]["byPlan"]["free"], 2)
        self.assertEqual(data["accounts"]["byStatus"], {"active": 1, "none": 2})
        self.assertEqual(data["activePaying"], 1)
        self.assertEqual(data["mrrChf"], 12.0)
        self.assertEqual(data["minutesUsedThisPeriod"], 10)
        self.assertEqual(data["trialAccounts"], 1)
        self.assertEqual(data["pendingNonprofit"], 0)
        self.assertEqual(data["eventPassesActive"], 1)
        for key in ("sessionsCreated7d", "sessionsCreated30d", "liveRooms", "recordingRooms"):
            self.assertIsInstance(data[key], int, key)
        self.assertNotIn("partnerEnquiries", data)
        self.assert_no_secrets(data)

    def test_overview_mrr_uses_yearly_twelfth_and_nonprofit_discount(self):
        paying, _, _ = self.seed()
        sub = accounts.subscription(paying)
        sub.term_end = sub.period_end + timedelta(days=330)
        self.assertEqual(self.admin.get("/api/admin/overview").json()["mrrChf"], round(119 / 12, 2))
        host = accounts.get(paying)
        host.nonprofit_status = "approved"
        host.nonprofit_until = datetime.now(timezone.utc) + timedelta(days=200)
        self.assertEqual(self.admin.get("/api/admin/overview").json()["mrrChf"], round(119 / 24, 2))

    def test_accounts_list_filters_and_pages(self):
        paying, trial, unverified = self.seed()
        data = self.admin.get("/api/admin/accounts").json()
        self.assertEqual(data["total"], 3)
        self.assertEqual({row["id"] for row in data["items"]}, {paying, trial, unverified})
        row = next(item for item in data["items"] if item["id"] == paying)
        self.assertEqual(row["email"], "payer@example.com")
        self.assertTrue(row["verified"])
        self.assertEqual(row["planId"], "community")
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["minutesUsed"], 10)
        self.assertEqual(row["allowanceMinutes"], 180)
        self.assertIsNotNone(row["currentPeriodEnd"])
        self.assertEqual(row["nonprofitStatus"], "none")
        for key in ("trialMinutesLeft", "createdAt", "lastLoginAt"):
            self.assertIn(key, row)
        trial_row = next(item for item in data["items"] if item["id"] == trial)
        self.assertEqual(trial_row["trialMinutesLeft"], 30)
        self.assertEqual(trial_row["passMinutesLeft"], 180)
        self.assert_no_secrets(data)

        q = self.admin.get("/api/admin/accounts", params={"q": "TRIAL@"}).json()
        self.assertEqual([r["id"] for r in q["items"]], [trial])
        self.assertEqual(self.admin.get("/api/admin/accounts", params={"q": paying}).json()["total"], 1)
        self.assertEqual(self.admin.get("/api/admin/accounts", params={"plan": "free"}).json()["total"], 2)
        self.assertEqual(self.admin.get("/api/admin/accounts", params={"status": "active"}).json()["total"], 1)
        self.assertEqual(self.admin.get("/api/admin/accounts", params={"status": "none"}).json()["total"], 2)
        paged = self.admin.get("/api/admin/accounts", params={"pageSize": 2, "page": 2}).json()
        self.assertEqual((paged["page"], paged["pages"], len(paged["items"])), (2, 2, 1))
        clamped = self.admin.get("/api/admin/accounts", params={"pageSize": 2, "page": 99}).json()
        self.assertEqual(clamped["page"], 2)

    def test_account_detail(self):
        paying, _, _ = self.seed()
        r = self.admin.get(f"/api/admin/accounts/{paying}")
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual(data["id"], paying)
        self.assertEqual(data["stripeSubscriptionId"], "sub_1")
        self.assertIsInstance(data["sessions"], list)
        self.assertIsInstance(data["passes"], list)
        self.assertIn("usageLast30Days", data)
        self.assert_no_secrets(data)
        self.assertEqual(self.admin.get("/api/admin/accounts/nope").status_code, 404)

    def test_deleted_accounts_are_left_out(self):
        paying, _, _ = self.seed()
        accounts.hosts[paying].deleted_at = datetime.now(timezone.utc)
        self.assertEqual(self.admin.get("/api/admin/accounts").json()["total"], 2)
        self.assertEqual(self.admin.get(f"/api/admin/accounts/{paying}").status_code, 404)

    def test_nonprofit_list_all_puts_pending_first(self):
        self.signup()
        r = self.client.post("/api/nonprofit/apply", json={
            "orgName": "Citizens Assembly Bern", "registryOrWebsite": "https://example.org",
            "intendedUse": "Deliberation", "category": "citizen_assembly"})
        self.assertEqual(r.status_code, 200, r.text)
        app_id = next(iter(billing.applications))
        r = self.admin.post(f"/api/admin/nonprofit/{app_id}/decision", headers=CSRF,
                            json={"approve": False, "note": "need more detail"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.admin.get("/api/admin/nonprofit").json()["applications"], [])
        listed = self.admin.get("/api/admin/nonprofit", params={"status": "all"}).json()["applications"]
        self.assertEqual([(a["id"], a["status"]) for a in listed], [(app_id, "rejected")])
        self.assertEqual(listed[0]["reviewerNote"], "need more detail")
        self.assertEqual(self.admin.get("/api/admin/overview").json()["pendingNonprofit"], 0)


class AdminStartupCheckTests(unittest.TestCase):
    PUBLIC = {"BILLING_MODE": "off", "STRIPE_SECRET_KEY": "", "WEB_CONCURRENCY": "",
              "PUBLIC_BASE_URL": "https://murmi.example", "HOST_AUTH_SECRET": "a-long-random-host-secret",
              "ADMIN_EMAIL": "admin@murmi.example", "ADMIN_PASSWORD": "x" * 32, "ADMIN_PASSWORD_HASH": "",
              "ADMIN_TOKEN": "", "MURMI_LOCAL_DEV": ""}

    def test_short_password_refused_on_public_deployment(self):
        with mock.patch.dict(os.environ, self.PUBLIC):
            startup_safety_checks(db_enabled=False)
            with mock.patch.dict(os.environ, {"ADMIN_PASSWORD": "short-password"}):
                with self.assertRaises(RuntimeError) as raised:
                    startup_safety_checks(db_enabled=False)
                self.assertIn("ADMIN_PASSWORD is shorter than 16", str(raised.exception))
                self.assertNotIn("short-password", str(raised.exception))
            with mock.patch.dict(os.environ, {"ADMIN_PASSWORD_HASH": "not-a-hash"}):
                with self.assertRaises(RuntimeError):
                    startup_safety_checks(db_enabled=False)
            with mock.patch.dict(os.environ, {"ADMIN_PASSWORD": "short", "ADMIN_PASSWORD_HASH": hash_password("x")}):
                startup_safety_checks(db_enabled=False)  # the hash is used; plaintext ignored
            with mock.patch.dict(os.environ, {"HOST_AUTH_SECRET": "change-me", "PUBLIC_BASE_URL": "http://murmi.example"}):
                with self.assertRaises(RuntimeError):
                    startup_safety_checks(db_enabled=False)

    def test_short_password_only_warns_locally(self):
        with mock.patch.dict(os.environ, {**self.PUBLIC, "PUBLIC_BASE_URL": "http://localhost:5173",
                                          "ADMIN_PASSWORD": "short-password"}):
            with mock.patch("builtins.print") as printed:
                startup_safety_checks(db_enabled=False)
            output = " ".join(str(c.args) for c in printed.call_args_list)
            self.assertIn("ADMIN_PASSWORD is shorter than 16", output)
            self.assertNotIn("short-password", output)

    def test_short_admin_token_refused_on_public_deployment(self):
        with mock.patch.dict(os.environ, {**self.PUBLIC, "ADMIN_EMAIL": "", "ADMIN_TOKEN": "short-token"}):
            with self.assertRaises(RuntimeError) as raised:
                startup_safety_checks(db_enabled=False)
            self.assertIn("ADMIN_TOKEN is shorter than 32", str(raised.exception))
            self.assertNotIn("short-token", str(raised.exception))
        with mock.patch.dict(os.environ, {**self.PUBLIC, "ADMIN_TOKEN": "t" * 32}):
            with self.assertRaises(RuntimeError):  # long but too few distinct characters
                startup_safety_checks(db_enabled=False)
        with mock.patch.dict(os.environ, {**self.PUBLIC, "ADMIN_TOKEN": GOOD_TOKEN}):
            startup_safety_checks(db_enabled=False)
        with mock.patch.dict(os.environ, {**self.PUBLIC, "PUBLIC_BASE_URL": "http://localhost:5173",
                                          "ADMIN_TOKEN": "short-token"}):
            with mock.patch("builtins.print") as printed:
                startup_safety_checks(db_enabled=False)
            self.assertIn("ADMIN_TOKEN is shorter than 32", " ".join(str(c.args) for c in printed.call_args_list))

    def test_public_base_url_required_with_admin_or_billing(self):
        unset = {**self.PUBLIC, "PUBLIC_BASE_URL": ""}
        for extra in ({"ADMIN_EMAIL": "admin@murmi.example"},
                      {"ADMIN_EMAIL": "", "ADMIN_TOKEN": GOOD_TOKEN},
                      {"ADMIN_EMAIL": "", "BILLING_MODE": "on"}):
            with mock.patch.dict(os.environ, {**unset, **extra}):
                with self.assertRaises(RuntimeError) as raised:
                    startup_safety_checks(db_enabled=True)
                self.assertIn("PUBLIC_BASE_URL is not set", str(raised.exception))
                with mock.patch.dict(os.environ, {"MURMI_LOCAL_DEV": "1"}), mock.patch("builtins.print"):
                    startup_safety_checks(db_enabled=True)
        with mock.patch.dict(os.environ, {**unset, "ADMIN_EMAIL": ""}):
            startup_safety_checks(db_enabled=False)  # plain self-host: nothing to protect

    def test_is_public_deployment_and_local_dev_flag(self):
        from backend.app.main import is_public_deployment

        with mock.patch.dict(os.environ, {**self.PUBLIC, "MURMI_LOCAL_DEV": ""}):
            self.assertTrue(is_public_deployment())
            with mock.patch.dict(os.environ, {"MURMI_LOCAL_DEV": "1"}):
                self.assertFalse(is_public_deployment())
                with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_live_x"}):
                    self.assertTrue(is_public_deployment())  # a live key always counts as public
            with mock.patch.dict(os.environ, {"PUBLIC_BASE_URL": "http://localhost:5173"}):
                self.assertFalse(is_public_deployment())

    def test_no_admin_email_means_no_admin_checks(self):
        with mock.patch.dict(os.environ, {**self.PUBLIC, "ADMIN_EMAIL": "", "ADMIN_PASSWORD": "x"}):
            startup_safety_checks(db_enabled=False)


if __name__ == "__main__":
    unittest.main()


class AdminNonprofitPaginationTests(AdminBase):
    def setUp(self):
        super().setUp()
        saved = dict(billing.applications)
        billing.applications.clear()
        self.addCleanup(lambda: (billing.applications.clear(), billing.applications.update(saved)))
        base = datetime(2026, 11, 1, tzinfo=timezone.utc)
        for i in range(7):
            billing.applications[f"p{i}"] = billing.NonprofitApplication(
                id=f"p{i}", host_id="none", org_name=f"Pending {i}", registry_or_website="x",
                intended_use="y", category="association", created_at=base + timedelta(hours=i))
        for i in range(4):
            billing.applications[f"d{i}"] = billing.NonprofitApplication(
                id=f"d{i}", host_id="none", org_name=f"Decided {i}", registry_or_website="x",
                intended_use="y", category="school", created_at=base,
                status="approved" if i % 2 else "rejected", reviewed_at=base + timedelta(days=i))
        self.assertEqual(self.login().status_code, 200)

    def get(self, query):
        r = self.admin.get(f"/api/admin/nonprofit{query}")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_pending_pages_oldest_first(self):
        first = self.get("?status=pending&page=1&pageSize=3")
        self.assertEqual((first["total"], first["pages"], first["page"]), (7, 3, 1))
        self.assertEqual([a["id"] for a in first["applications"]], ["p0", "p1", "p2"])
        last = self.get("?status=pending&page=3&pageSize=3")
        self.assertEqual([a["id"] for a in last["applications"]], ["p6"])

    def test_decided_newest_first_and_page_clamped(self):
        data = self.get("?status=decided&page=99&pageSize=2")
        self.assertEqual((data["total"], data["pages"], data["page"]), (4, 2, 2))
        self.assertEqual([a["id"] for a in data["applications"]], ["d1", "d0"])

    def test_page_size_bounded(self):
        data = self.get("?status=all&pageSize=1000")
        self.assertEqual(data["pageSize"], 100)
        self.assertEqual(data["total"], 11)
        self.assertEqual(data["applications"][0]["id"], "p0")

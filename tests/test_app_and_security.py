"""Comprehensive functional, business-logic, and security test suite."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import timedelta
from unittest.mock import MagicMock, patch

# Isolate test environment before importing app modules
_TMP_DIR = tempfile.mkdtemp(prefix="mm_test_")
os.environ["APP_ENV"] = "development"
os.environ["DISABLE_HL_BOOTSTRAP"] = "1"
os.environ["ALLOW_DEV_OTP_LOG"] = "true"
os.environ["FLASK_SECRET_KEY"] = "test-secret-key-at-least-32-chars-long-123456"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module  # noqa: E402
import data_source  # noqa: E402
import db as db_module  # noqa: E402
from config import Config  # noqa: E402
from data_source import Bar  # noqa: E402
from security import compute_instamojo_mac, is_safe_next_url  # noqa: E402


class _MockStockSource:
    name = "yfinance"
    suggested_symbols = ["RELIANCE.NS", "TCS.NS"]
    price = 1000.0

    def history(self, symbol: str, interval: str, lookback: int):
        return [
            Bar(time=1700000000, open=990.0, high=1010.0, low=985.0, close=self.price, volume=1000.0),
        ]

    def quote(self, symbol: str, interval: str):
        return Bar(time=1700000060, open=998.0, high=1012.0, low=995.0, close=self.price, volume=500.0)


class MarketMasterBusinessSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_file = os.path.join(_TMP_DIR, "test.db").replace("\\", "/")
        db_module.rebind_engine(f"sqlite:///{cls.db_file}")
        cls.flask_app = app_module.create_app()
        cls.flask_app.config["TESTING"] = True
        cls.mock_src = _MockStockSource()
        data_source.register(cls.mock_src)

    def setUp(self):
        # Clean tables between tests
        db = db_module.SessionLocal()
        for tbl in reversed(db_module.Base.metadata.sorted_tables):
            db.execute(tbl.delete())
        db.commit()
        db_module.SessionLocal.remove()
        self.mock_src.price = 1000.0
        self.client = self.flask_app.test_client()

    def _get_csrf(self, client=None) -> str:
        c = client or self.client
        r = c.get("/api/auth/me")
        self.assertEqual(r.status_code, 200)
        return r.get_json()["csrf_token"]

    def _login_via_otp(self, email: str, name: str = "Test Trader", client=None) -> tuple:
        c = client or self.client
        csrf = self._get_csrf(c)
        captured_code = {}

        with patch("auth.generate_otp_code", return_value="654321"):
            r = c.post(
                "/api/auth/otp/request",
                json={"email": email},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
            captured_code["otp"] = "654321"

        r2 = c.post(
            "/api/auth/otp/verify",
            json={"email": email, "otp": captured_code["otp"], "name": name},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r2.status_code, 200, r2.get_data(as_text=True))
        body = r2.get_json()
        return body["user"], body["csrf_token"]

    # ------------------------------------------------------------------
    # 1. Existing Bugs, Routes, Headers & Market Validation
    # ------------------------------------------------------------------

    def test_routes_and_security_headers(self):
        for route in ("/", "/login", "/pricing", "/download", "/privacy", "/terms", "/refund", "/healthz"):
            resp = self.client.get(route)
            self.assertEqual(resp.status_code, 200, f"Route {route} failed")
            self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(resp.headers.get("X-Frame-Options"), "SAMEORIGIN")
            self.assertIn("Content-Security-Policy", resp.headers)

        # Former crash route /MarketMaster.apk must redirect safely instead of NameError
        apk_resp = self.client.get("/MarketMaster.apk")
        self.assertEqual(apk_resp.status_code, 302)
        self.assertIn("/download", apk_resp.location)

        # Protected pages require login
        self.assertEqual(self.client.get("/journal").status_code, 302)
        self.assertEqual(self.client.get("/educator").status_code, 302)

        # API validation + Cache-Control no-store
        bad_sym = self.client.get("/api/history?source=yfinance&symbol=BAD$SYM!&interval=5m")
        self.assertEqual(bad_sym.status_code, 400)
        self.assertIn("no-store", bad_sym.headers.get("Cache-Control", ""))

    # ------------------------------------------------------------------
    # 2. CSRF, Email OTP & Brute-Force Security
    # ------------------------------------------------------------------

    def test_csrf_and_otp_security(self):
        # Missing CSRF rejected on POST
        r_no_csrf = self.client.post("/api/auth/otp/request", json={"email": "user@example.com"})
        self.assertEqual(r_no_csrf.status_code, 403)

        csrf = self._get_csrf()

        # Request OTP
        with patch("auth.generate_otp_code", return_value="246810"):
            r_req = self.client.post(
                "/api/auth/otp/request",
                json={"email": "sec@example.com"},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(r_req.status_code, 200)

        # Verify OTP is hashed in DB (never plaintext)
        db = db_module.SessionLocal()
        otp_row = db.query(db_module.EmailOTP).filter(db_module.EmailOTP.email == "sec@example.com").first()
        self.assertIsNotNone(otp_row)
        self.assertNotEqual(otp_row.otp_hash, "246810")
        self.assertEqual(len(otp_row.otp_hash), 64)

        # Cooldown rejects immediate resend
        r_cool = self.client.post(
            "/api/auth/otp/request",
            json={"email": "sec@example.com"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r_cool.status_code, 429)

        # 5 wrong OTP guesses lock the OTP
        for _ in range(5):
            r_bad = self.client.post(
                "/api/auth/otp/verify",
                json={"email": "sec@example.com", "otp": "000000"},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(r_bad.status_code, 401)

        # Even the right OTP is now blocked because attempts exhausted
        r_locked = self.client.post(
            "/api/auth/otp/verify",
            json={"email": "sec@example.com", "otp": "246810"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r_locked.status_code, 400)

        # Wait-bypass cooldown check via new email + single-use replay guard
        user, new_csrf = self._login_via_otp("sec2@example.com")
        self.assertNotEqual(new_csrf, csrf)  # Session + CSRF rotated on login!
        r_replay = self.client.post(
            "/api/auth/otp/verify",
            json={"email": "sec2@example.com", "otp": "654321"},
            headers={"X-CSRF-Token": new_csrf},
        )
        self.assertEqual(r_replay.status_code, 400)

        # Brevo HTTPS API email provider test (port 443 cloud delivery)
        mock_brevo = MagicMock()
        mock_brevo.ok = True
        with patch.object(Config, "BREVO_API_KEY", "xkeysib-test-key"), \
             patch("auth.requests.post", return_value=mock_brevo) as brevo_spy:
            r_brevo = self.client.post(
                "/api/auth/otp/request",
                json={"email": "brevo@example.com"},
                headers={"X-CSRF-Token": new_csrf},
            )
            self.assertEqual(r_brevo.status_code, 200)
            self.assertFalse(r_brevo.get_json()["dev_mode"])
            self.assertEqual(r_brevo.get_json()["message"], "6-digit OTP sent to your email.")
            self.assertIn("api.brevo.com", brevo_spy.call_args.args[0])

    # ------------------------------------------------------------------
    # 3. Google OAuth Security & Open Redirect Guard
    # ------------------------------------------------------------------

    def test_google_oauth_and_redirect_safety(self):
        self.assertEqual(is_safe_next_url("//evil.com"), "/")
        self.assertEqual(is_safe_next_url("https://evil.com"), "/")
        self.assertEqual(is_safe_next_url("/pricing"), "/pricing")

        with patch.object(Config, "GOOGLE_CLIENT_ID", "test-client-id"), \
             patch.object(Config, "GOOGLE_CLIENT_SECRET", "test-client-secret"):
            start = self.client.get("/auth/google/start?next=/pricing")
            self.assertEqual(start.status_code, 302)
            self.assertIn("accounts.google.com", start.location)

            # State mismatch rejected (also consumes single-use oauth_state)
            bad_state = self.client.get("/auth/google/callback?state=wrong&code=abc")
            self.assertEqual(bad_state.status_code, 302)
            self.assertIn("oauth_state_mismatch", bad_state.location)

            # Start fresh OAuth flow for valid verification
            start2 = self.client.get("/auth/google/start?next=/pricing")
            self.assertEqual(start2.status_code, 302)

            with self.client.session_transaction() as sess:
                state = sess["oauth_state"]
                nonce = sess["oauth_nonce"]

            mock_tok_resp = MagicMock()
            mock_tok_resp.json.return_value = {"id_token": "fake.jwt.token"}
            mock_tok_resp.raise_for_status.return_value = None

            with patch("auth.requests.post", return_value=mock_tok_resp), \
                 patch("auth.google_id_token.verify_oauth2_token", return_value={
                     "sub": "google-sub-999",
                     "email": "guser@gmail.com",
                     "email_verified": True,
                     "name": "Google Trader",
                     "picture": "https://lh3.googleusercontent.com/a/avatar",
                     "nonce": nonce,
                 }):
                ok_cb = self.client.get(f"/auth/google/callback?state={state}&code=goodcode")
                self.assertEqual(ok_cb.status_code, 302)
                self.assertTrue(ok_cb.location.endswith("/pricing"))

            me = self.client.get("/api/auth/me").get_json()["user"]
            self.assertEqual(me["email"], "guser@gmail.com")
            self.assertTrue(me["email_verified"])

    # ------------------------------------------------------------------
    # 4. Instamojo Payments, MAC Verification & Idempotency
    # ------------------------------------------------------------------

    def test_instamojo_payment_security_and_idempotency(self):
        user, csrf = self._login_via_otp("payer@example.com")

        with patch.object(Config, "INSTAMOJO_API_KEY", "test_key"), \
             patch.object(Config, "INSTAMOJO_AUTH_TOKEN", "test_tok"), \
             patch.object(Config, "INSTAMOJO_SALT", "secret_salt_123"):

            mock_create = MagicMock()
            mock_create.ok = True
            mock_create.content = b"1"
            mock_create.json.return_value = {
                "success": True,
                "payment_request": {
                    "id": "PR_TEST_101",
                    "longurl": "https://test.instamojo.com/@demo/PR_TEST_101",
                },
            }

            with patch("payments.requests.post", return_value=mock_create) as post_spy:
                # Client attempts to pass bogus low amount=1 -> server MUST ignore and send 299
                res = self.client.post(
                    "/api/payments/instamojo/create",
                    json={"plan_code": "pro_monthly", "amount": 1},
                    headers={"X-CSRF-Token": csrf},
                )
                self.assertEqual(res.status_code, 200)
                sent_data = post_spy.call_args.kwargs["data"]
                self.assertEqual(sent_data["amount"], "299")

            # Tampered webhook with bad MAC rejected 403
            bad_wh = self.client.post(
                "/payments/instamojo/webhook",
                data={
                    "payment_request_id": "PR_TEST_101",
                    "payment_id": "MOJO_1",
                    "status": "Credit",
                    "amount": "299.00",
                    "mac": "0000000000000000000000000000000000000000",
                },
            )
            self.assertEqual(bad_wh.status_code, 403)

            # Tampered amount with valid MAC rejected 400
            low_payload = {
                "payment_request_id": "PR_TEST_101",
                "payment_id": "MOJO_1",
                "status": "Credit",
                "amount": "10.00",
            }
            low_payload["mac"] = compute_instamojo_mac(low_payload, "secret_salt_123")
            low_wh = self.client.post("/payments/instamojo/webhook", data=low_payload)
            self.assertEqual(low_wh.status_code, 400)

            # Valid webhook activates Pro for 30 days
            good_payload = {
                "payment_request_id": "PR_TEST_101",
                "payment_id": "MOJO_REAL_1",
                "status": "Credit",
                "amount": "299.00",
            }
            good_payload["mac"] = compute_instamojo_mac(good_payload, "secret_salt_123")
            ok_wh = self.client.post("/payments/instamojo/webhook", data=good_payload)
            self.assertEqual(ok_wh.status_code, 200)

            db = db_module.SessionLocal()
            u_obj = db.query(db_module.User).filter(db_module.User.email == "payer@example.com").first()
            first_exp = u_obj.plan_expires_at
            self.assertEqual(u_obj.plan, "pro")

            # Idempotent callback with Instamojo server verify does NOT double-credit days
            mock_get = MagicMock()
            mock_get.ok = True
            mock_get.content = b"1"
            mock_get.json.return_value = {
                "success": True,
                "payment_request": {
                    "id": "PR_TEST_101",
                    "amount": "299.00",
                    "payment": {"payment_id": "MOJO_REAL_1", "status": "Credit", "amount": "299.00"},
                },
            }
            with patch("payments.requests.get", return_value=mock_get):
                cb = self.client.get("/payments/instamojo/callback?payment_request_id=PR_TEST_101&payment_id=MOJO_REAL_1")
                self.assertEqual(cb.status_code, 302)
                self.assertIn("status=success", cb.location)

            db2 = db_module.SessionLocal()
            u_refreshed = db2.query(db_module.User).filter(db_module.User.email == "payer@example.com").first()
            self.assertEqual(u_refreshed.plan_expires_at, first_exp)

            # Pro user CAN now place Bar-by-Bar Replay trade and save >5 backtests!
            p_csrf = self._get_csrf()
            r_rep_ok = self.client.post(
                "/api/paper/orders",
                json={"source": "yfinance", "symbol": "TCS.NS", "side": "long", "qty": 2, "is_replay": True, "replay_price": 3500},
                headers={"X-CSRF-Token": p_csrf},
            )
            self.assertEqual(r_rep_ok.status_code, 200)

            for idx in range(6):
                r_bt = self.client.post(
                    "/api/backtests",
                    json={
                        "source": "yfinance", "symbol": "TCS.NS", "interval": "5m",
                        "strategy_id": "ema_cross", "strategy_name": "EMA Cross",
                        "capital": 100000, "total_return_pct": 12.5 + idx, "win_rate_pct": 55.0,
                        "max_drawdown_pct": 4.2, "profit_factor": 1.8, "sharpe": 1.4, "total_trades": 14,
                    },
                    headers={"X-CSRF-Token": p_csrf},
                )
                self.assertEqual(r_bt.status_code, 200)

    # ------------------------------------------------------------------
    # 5. Option A Paper Trading, Anti-Cheat, IDOR, Journal & CSV Guard
    # ------------------------------------------------------------------

    def test_paper_trading_and_journal_security(self):
        user_a, csrf_a = self._login_via_otp("tradera@example.com")

        # Free user blocked from 4-chart layout & replay
        r_lay = self.client.post("/api/layout", json={"pane_count": 4, "panes": []}, headers={"X-CSRF-Token": csrf_a})
        self.assertEqual(r_lay.status_code, 403)
        r_rep = self.client.post(
            "/api/paper/orders",
            json={"source": "yfinance", "symbol": "TCS.NS", "side": "long", "qty": 1, "is_replay": True, "replay_price": 1000},
            headers={"X-CSRF-Token": csrf_a},
        )
        self.assertEqual(r_rep.status_code, 403)

        # Invalid Stop Loss above Long entry rejected
        r_bad_sl = self.client.post(
            "/api/paper/orders",
            json={"source": "yfinance", "symbol": "TCS.NS", "side": "long", "qty": 10, "stop_loss": 1200},
            headers={"X-CSRF-Token": csrf_a},
        )
        self.assertEqual(r_bad_sl.status_code, 400)

        # Execute valid Long order: server MUST use authoritative price 1000.0 even if client attempts spoof
        self.mock_src.price = 1000.0
        r_buy = self.client.post(
            "/api/paper/orders",
            json={"source": "yfinance", "symbol": "TCS.NS", "side": "long", "qty": 10, "client_price": 1},
            headers={"X-CSRF-Token": csrf_a},
        )
        self.assertEqual(r_buy.status_code, 200)
        pos_id = r_buy.get_json()["position"]["id"]
        self.assertEqual(r_buy.get_json()["position"]["avg_entry_price"], 1000.0)
        # Cash = 1,000,000 - 10,000 - 5 (0.05% fee) = 989,995
        self.assertAlmostEqual(r_buy.get_json()["cash"], 989995.0, places=2)

        # User B cannot close User A's position (IDOR protection)
        client_b = self.flask_app.test_client()
        _, csrf_b = self._login_via_otp("traderb@example.com", client=client_b)
        r_idor = client_b.post(f"/api/paper/positions/{pos_id}/close", json={}, headers={"X-CSRF-Token": csrf_b})
        self.assertEqual(r_idor.status_code, 404)

        # Price rises to 1100.0 -> close position with formula-injection attempt in notes
        self.mock_src.price = 1100.0
        r_close = self.client.post(
            f"/api/paper/positions/{pos_id}/close",
            json={"notes": "=HYPERLINK(\"http://evil.com\")", "mood": "disciplined"},
            headers={"X-CSRF-Token": csrf_a},
        )
        self.assertEqual(r_close.status_code, 200)
        # Gross PnL = +1000, Fees = 5 + 5.5 = 10.5 => Net PnL = 989.5
        self.assertAlmostEqual(r_close.get_json()["trade"]["net_pnl"], 989.5, places=2)
        self.assertAlmostEqual(r_close.get_json()["cash"], 1000989.5, places=2)

        # Verify CSV export neutralizes leading '=' formula injection
        csv_resp = self.client.get("/api/journal/export.csv")
        self.assertEqual(csv_resp.status_code, 200)
        csv_text = csv_resp.get_data(as_text=True)
        self.assertIn("'=HYPERLINK", csv_text)

        # Double-close attempt returns 404 (not double-crediting cash!)
        r_dup_close = self.client.post(f"/api/paper/positions/{pos_id}/close", json={}, headers={"X-CSRF-Token": csrf_a})
        self.assertEqual(r_dup_close.status_code, 404)

        # Short trade verification (sell @ 200, buy back @ 180 -> profit)
        self.mock_src.price = 200.0
        r_short = self.client.post(
            "/api/paper/orders",
            json={"source": "yfinance", "symbol": "ITC.NS", "side": "short", "qty": 10},
            headers={"X-CSRF-Token": csrf_a},
        )
        self.assertEqual(r_short.status_code, 200)
        short_id = r_short.get_json()["position"]["id"]
        self.mock_src.price = 180.0
        r_short_close = self.client.post(f"/api/paper/positions/{short_id}/close", json={}, headers={"X-CSRF-Token": csrf_a})
        self.assertEqual(r_short_close.status_code, 200)
        # Gross PnL = (200 - 180)*10 = 200; fees = 1.0 + 0.9 = 1.9 => Net PnL = 198.1
        self.assertAlmostEqual(r_short_close.get_json()["trade"]["net_pnl"], 198.1, places=2)

    # ------------------------------------------------------------------
    # 6. Option D Educator Cohorts, White-Label & Leaderboards
    # ------------------------------------------------------------------

    def test_educator_cohorts_and_leaderboard(self):
        # Free user cannot create cohort
        edu_user, edu_csrf = self._login_via_otp("sir@academy.in", name="Mentor Sir")
        r_deny = self.client.post(
            "/api/batches",
            json={"name": "Batch 1", "org_name": "Alpha Academy"},
            headers={"X-CSRF-Token": edu_csrf},
        )
        self.assertEqual(r_deny.status_code, 403)

        # Grant Educator plan in DB
        db = db_module.SessionLocal()
        u_obj = db.query(db_module.User).filter(db_module.User.id == edu_user["id"]).first()
        u_obj.plan = "educator"
        u_obj.plan_expires_at = db_module.utcnow() + timedelta(days=30)
        db.commit()

        # Malicious brand color sanitized safely to default #3b82f6
        r_create = self.client.post(
            "/api/batches",
            json={
                "name": "Nifty Cohort Jan",
                "org_name": "Alpha Academy",
                "brand_color": "red;background:url(evil)",
                "starting_capital": 500000,
            },
            headers={"X-CSRF-Token": edu_csrf},
        )
        self.assertEqual(r_create.status_code, 200)
        batch = r_create.get_json()["batch"]
        self.assertEqual(batch["brand_color"], "#3b82f6")
        invite_code = batch["invite_code"]
        batch_id = batch["id"]

        # Student joins cohort and unlocks Replay + 4-pane layout inside cohort!
        stud_client = self.flask_app.test_client()
        _, stud_csrf = self._login_via_otp("student@college.edu", name="Riya", client=stud_client)

        # Outsider blocked from leaderboard before joining
        self.assertEqual(stud_client.get(f"/api/batches/{batch_id}/leaderboard").status_code, 403)

        r_join = stud_client.post(
            "/api/batches/join",
            json={"invite_code": invite_code},
            headers={"X-CSRF-Token": stud_csrf},
        )
        self.assertEqual(r_join.status_code, 200)

        # Student unlocks 4-pane layout & replay via active cohort!
        r_stud_lay = stud_client.post("/api/layout", json={"pane_count": 4, "panes": []}, headers={"X-CSRF-Token": stud_csrf})
        self.assertEqual(r_stud_lay.status_code, 200)

        # Student places & closes a cohort trade
        self.mock_src.price = 500.0
        o_res = stud_client.post(
            "/api/paper/orders",
            json={"source": "yfinance", "symbol": "SBIN.NS", "side": "long", "qty": 100, "mode": "batch"},
            headers={"X-CSRF-Token": stud_csrf},
        )
        self.assertEqual(o_res.status_code, 200)
        pid = o_res.get_json()["position"]["id"]

        self.mock_src.price = 550.0
        c_res = stud_client.post(
            f"/api/paper/positions/{pid}/close",
            json={},
            headers={"X-CSRF-Token": stud_csrf},
        )
        self.assertEqual(c_res.status_code, 200)

        # Leaderboard ranks Riya #1 with positive return
        lb = stud_client.get(f"/api/batches/{batch_id}/leaderboard").get_json()["leaderboard"]
        self.assertEqual(lb[0]["name"], "Riya")
        self.assertEqual(lb[0]["rank"], 1)
        self.assertGreater(lb[0]["net_pnl"], 4900.0)

        # Student cannot reset or export educator CSV
        self.assertEqual(stud_client.post(f"/api/batches/{batch_id}/reset", headers={"X-CSRF-Token": stud_csrf}).status_code, 403)
        self.assertEqual(stud_client.get(f"/api/batches/{batch_id}/leaderboard.csv").status_code, 403)

        # Educator can reset cohort round cleanly
        self.assertEqual(self.client.post(f"/api/batches/{batch_id}/reset", headers={"X-CSRF-Token": edu_csrf}).status_code, 200)
        lb_after = self.client.get(f"/api/batches/{batch_id}/leaderboard").get_json()["leaderboard"]
        self.assertEqual(lb_after[0]["net_pnl"], 0.0)


    def test_xss_escaping_in_user_name_and_template(self):
        _, csrf = self._login_via_otp("xss@example.com", name="</script><script>alert(1)</script>")
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("</script><script>alert(1)</script>", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)

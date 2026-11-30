"""Offline reproductions of delayed sessions and stale captcha visibility."""

import os
import unittest
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import lottery
from excel_manager.safe_logs import failure_reason, safe_message


class LoginSessionRegressionTests(unittest.TestCase):
    def setUp(self):
        self.clock = 1000.0
        self.started = self.clock
        self.solves = []
        self.page = MagicMock()
        self.page.url = "https://m.example.invalid/"
        self.page.locator.return_value.is_visible.return_value = True
        self.page.wait_for_timeout.side_effect = lambda ms: self.advance(ms / 1000)
        stack = self.enterContext(ExitStack())
        stack.enter_context(patch.dict(os.environ, {
            "LOGIN_SESSION_GRACE_SECONDS": "45", "LOGIN_CHALLENGE_ROUNDS": "2",
            "LOGIN_TIMEOUT_SECONDS": "120", "LOGIN_POLL_INTERVAL_SECONDS": "1",
        }))
        stack.enter_context(patch("lottery.time.time", side_effect=lambda: self.clock))
        stack.enter_context(patch("lottery.time.monotonic", side_effect=lambda: self.clock))
        stack.enter_context(patch("lottery.time.sleep", side_effect=self.advance))
        stack.enter_context(patch("lottery.log"))
        stack.enter_context(patch("lottery.goto_with_retry"))
        stack.enter_context(patch("lottery.random_delay"))
        stack.enter_context(patch("lottery.click_account_login_tab", return_value=True))
        stack.enter_context(patch("lottery.visible_locator", return_value=MagicMock()))
        stack.enter_context(patch("lottery.detect_password_error", return_value=False))
        stack.enter_context(patch("lottery.solve_login_slider", side_effect=self.solve))

    def advance(self, seconds):
        self.clock += seconds

    def solve(self, page):
        self.solves.append(self.clock - self.started)
        self.advance(4)

    def passport(self, ready_after):
        def cookies(context):
            if self.clock - self.started >= ready_after:
                return {"tgc": "fictional-ticket", lottery.PROD_CAS_COOKIE: "fictional-session"}
            return {}

        with patch("lottery.current_login_cookies", side_effect=cookies):
            return lottery.login_passport(self.page, MagicMock(), "DEMO001A", "fiction.pass.")

    def test_visible_challenge_does_not_interrupt_delayed_passport_session(self):
        result = self.passport(18)
        self.assertEqual(result["tgc"], "fictional-ticket")
        self.assertEqual(self.solves, [0])
        self.assertEqual(self.clock - self.started, 18)

    def test_second_challenge_only_runs_after_first_session_grace(self):
        result = self.passport(60)
        self.assertIn(lottery.PROD_CAS_COOKIE, result)
        self.assertEqual(self.solves, [0, 49])
        self.assertEqual(self.clock - self.started, 60)

    def test_repeated_challenge_gets_full_grace_after_final_attempt(self):
        with self.assertRaisesRegex(lottery.LotteryError, "反复重置"):
            self.passport(float("inf"))
        self.assertEqual(self.solves, [0, 49])
        self.assertEqual(self.clock - self.started, 98)

    def test_session_arriving_at_final_grace_boundary_is_accepted(self):
        self.assertIn("tgc", self.passport(98))
        self.assertEqual(self.solves, [0, 49])

    def test_hidden_challenge_without_session_times_out_without_more_drags(self):
        self.page.locator.return_value.is_visible.side_effect = lambda **kw: not self.solves
        with self.assertRaisesRegex(lottery.LotteryError, "会话未建立"):
            self.passport(float("inf"))
        self.assertEqual(self.solves, [0])
        self.assertEqual(self.clock - self.started, 49)

    def test_one_round_configuration_still_waits_for_session(self):
        with patch.dict(os.environ, {"LOGIN_CHALLENGE_ROUNDS": "1"}):
            with self.assertRaisesRegex(lottery.LotteryError, "反复重置"):
                self.passport(float("inf"))
        self.assertEqual(self.solves, [0])
        self.assertEqual(self.clock - self.started, 49)

    def test_session_grace_does_not_extend_overall_login_deadline(self):
        with patch.dict(os.environ, {"LOGIN_TIMEOUT_SECONDS": "60", "LOGIN_SESSION_GRACE_SECONDS": "100"}):
            with self.assertRaisesRegex(lottery.LotteryError, "登录完成超时"):
                self.passport(float("inf"))
        self.assertEqual(self.solves, [0])
        self.assertEqual(self.clock - self.started, 60)

    def test_mobile_token_is_checked_even_when_challenge_still_appears_visible(self):
        self.page.evaluate.side_effect = lambda *a: (
            {"accessToken": "fictional-mobile-token"} if self.clock - self.started >= 18 else {}
        )
        with patch("lottery.ROOT_DOMAIN", "example.invalid"), \
             patch("lottery._slider_is_visible", return_value=True):
            token = lottery.login_mobile(self.page, "DEMO001A", "fiction.pass.")
        self.assertEqual(token, "fictional-mobile-token")
        self.assertEqual(self.solves, [0])
        self.assertEqual(self.clock - self.started, 18)
        self.assertEqual(self.page.remove_listener.call_count, 2)


class LoginDiagnosticTests(unittest.TestCase):
    def test_session_failures_preserve_cause_without_asserting_password_validity(self):
        reset = failure_reason("登录挑战反复重置，已达到本机两轮上限，转交新 Runner")
        expired = failure_reason("登录挑战已结束但服务端会话未建立，转交新 Runner")
        self.assertNotEqual(reset, expired)
        self.assertIn("重复出现", reset)
        self.assertIn("等待会话超时", expired)
        for detail in (reset, expired):
            self.assertNotIn("非密码错误", detail)
            self.assertNotIn("密码正确", detail)

    def test_api_diagnostics_keep_operation_but_drop_raw_response_and_credentials(self):
        raw = "获取兑换状态失败: DEMO001A fiction.pass. token=fictional-session"
        self.assertEqual(failure_reason(raw), "获取金豆兑换状态失败")
        self.assertEqual(safe_message("账号 DEMO001A 执行失败: " + raw),
                         "账号执行失败：获取金豆兑换状态失败")

    def test_child_and_parent_sanitization_preserve_the_same_reason(self):
        for raw in (
            "登录挑战反复重置，最终等待后仍未建立会话，转交新 Runner",
            "登录挑战已结束但服务端会话未建立，转交新 Runner",
            "获取兑换状态失败: fictional-session",
            "活动接口未返回 JSON: POST /fictional-api",
            "活动接口 HTTP 失败: POST /fictional-api HTTP 503",
        ):
            with self.subTest(raw=raw):
                reason = failure_reason(raw)
                self.assertEqual(failure_reason(reason), reason)
                once = safe_message("账号 DEMO001A 执行失败: " + raw)
                self.assertEqual(safe_message(once), once)
                self.assertNotIn("fictional", once)


if __name__ == "__main__":
    unittest.main()

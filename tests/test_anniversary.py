import os
import unittest
from unittest.mock import MagicMock, call, patch

from lottery import (
    BLIND_BOX_PATH,
    CAMPAIGN_CONFIG_PATH,
    CAMPAIGN_URL,
    DEFAULT_ACTIVITY_CODE,
    EXCHANGE_CHANCE_PATH,
    LUCKY_COUNT_PATH,
    TURN_PATH,
    USER_INFO_PATH,
    VOUCHER_DETAIL_PATH,
    WWW_ORIGIN,
    CampaignClient,
    LotteryError,
    PrizeRecord,
    SSOData,
    execute_account,
)


class AnniversaryTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {
            "LOTTERY_MODE": "campaign", "LOTTERY_ACTIVITY_CODE": "",
            "ACTIVITY_ACCESS_ID": "", "TOKEN_CHECK_ONLY": "false",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.page = MagicMock()
        self.client = CampaignClient(self.page, SSOData("A001", "sid", "session", "key"), {"value": "key"})

    def test_entry_and_dynamic_configuration_match_new_activity(self):
        if WWW_ORIGIN:
            self.assertEqual(CAMPAIGN_URL, f"{WWW_ORIGIN}/20th?tab=seckill")
        self.assertEqual(DEFAULT_ACTIVITY_CODE, "LAJH1")
        with patch.object(self.client, "_request_page", return_value={
            "success": True, "code": 200, "data": {"lotteryActivityId": "LIVE-CODE"},
        }) as request:
            self.client.refresh_activity_config()
        request.assert_called_once_with("POST", CAMPAIGN_CONFIG_PATH, {})
        self.assertEqual(self.client.activity_code, "LIVE-CODE")
        self.assertEqual(self.client.activity_access_id, "")
        self.assertEqual(self.client.activity_name, "20周年好运转盘")

    def test_invalid_configuration_stops_before_identity_or_draw_requests(self):
        for payload in ({"success": False}, {"success": True, "data": {}},
                        {"success": True, "data": {"lotteryActivityId": "invalid code"}}):
            with self.subTest(payload=payload), patch("lottery.goto_with_retry"), \
                 patch.object(self.client, "_request_page", return_value=payload) as request:
                with self.assertRaises(LotteryError):
                    self.client.open_and_verify()
                request.assert_called_once_with("POST", CAMPAIGN_CONFIG_PATH, {})

    def test_exchange_uses_anniversary_endpoints_without_old_access_id(self):
        with patch.object(self.client, "request", return_value={
            "success": True, "data": {"price": 5, "exchangeNum": 1, "exchangeMaxNum": 3},
        }) as request, patch("lottery.random_delay"):
            self.assertEqual(self.client.exchange_detail()["remaining"], 2)
            self.assertTrue(self.client.exchange_once(1)[0])
        self.assertEqual(request.call_args_list, [
            call("POST", VOUCHER_DETAIL_PATH, {}),
            call("POST", EXCHANGE_CHANCE_PATH, {}),
        ])

    def test_draw_and_count_use_runtime_activity_code(self):
        self.client.activity_code = "LIVE-CODE"
        with patch.object(self.client, "request", side_effect=[
            {"success": True, "data": {"count": 2}},
            {"success": True, "data": {"prizeList": [{"prizeTitle": "6金豆"}]}},
        ]) as request, patch("lottery.random_delay"):
            self.assertEqual(self.client.lucky_count(), 2)
            self.assertEqual(self.client.draw_once(1)[1][0].title, "6金豆")
        self.assertEqual(request.call_args_list, [
            call("POST", LUCKY_COUNT_PATH, {"activityCode": "LIVE-CODE"}),
            call("POST", TURN_PATH, {"clientType": "WEB", "activityCode": "LIVE-CODE", "luckyKey": ""}),
        ])

    def test_account_draws_existing_and_exchanged_chances_then_checks_zero(self):
        from lottery import LotteryCycleResult
        with patch("lottery.require_brand_token"), patch("lottery.sync_playwright"), \
             patch("lottery.login_passport"), patch("lottery.inject_pc_sso"), \
             patch("lottery.establish_pc_sso", return_value=self.client.sso), \
             patch("lottery.CampaignClient") as factory, \
             patch("lottery.run_draw_exchange_cycle") as cycle:
            client = factory.return_value
            client.is_3d = False
            client.activity_code = "LAJH1"
            client.activity_access_id = ""
            client.activity_name = "20周年好运转盘"
            client.open_and_verify.return_value = {"body": {"customerCode": "A001", "canUseVoucher": 7}}
            client.lucky_count.side_effect = [2, 0]
            detail = {"exchange_num": 0, "exchange_max": 3, "remaining": 3}
            client.exchange_detail.return_value = detail
            cycle.return_value = LotteryCycleResult([PrizeRecord(n, "6金豆") for n in range(1, 6)], 0, 3, 3)
            client.request.return_value = {"body": {"canUseVoucher": 22}}
            result = execute_account("A001", "test-password", 1)
        cycle.assert_called_once_with(client, 2, detail)
        self.assertTrue(result["success"])
        self.assertEqual(result["draw_count"], 5)
        self.assertEqual(result["exchange_succeeded"], 3)
        self.assertEqual(result["final_chance_check"], 0)
        self.assertFalse(result["unfinished"])
        self.assertEqual(result["blind_box_coupons"], [])
        client.request.assert_called_once_with("GET", USER_INFO_PATH)
        self.assertFalse(any(BLIND_BOX_PATH in str(c) for c in client.mock_calls))


if __name__ == "__main__":
    unittest.main()

import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import competitor_monitor as monitor


class CompetitorMonitorTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(monitor, "STATE_FILE", Path(temporary) / "state.json"))
        self.enterContext(patch.object(monitor, "COMPETITORS", monitor.COMPETITORS[:2]))
        self.dadata = self.enterContext(patch.object(monitor, "fetch_dadata_party"))
        self.financials = self.enterContext(patch.object(monitor, "fetch_financials", return_value=None))
        self.tenders = self.enterContext(patch.object(monitor, "fetch_tenders", return_value=None))
        self.send = self.enterContext(patch.object(monitor, "send_telegram", return_value=True))
        self.inn, self.other_inn = (competitor["inn"] for competitor in monitor.COMPETITORS)
        self.env = {"DADATA_TOKEN": "test", "TG_BOT_TOKEN": "test"}
        self.set_directors("Анна", "Борис")

    def set_directors(self, first, second):
        self.dadata.side_effect = lambda inn, token: {
            "management": {"name": first if inn == self.inn else second}
        }

    def test_no_changes_means_no_telegram(self):
        monitor.save_state({self.inn: {"director": "Анна"}, self.other_inn: {"director": "Борис"}})
        monitor.collect(self.env)
        self.assertTrue(monitor.deliver(self.env))
        self.send.assert_not_called()

    def test_nighttime_changes_are_delivered_in_the_morning(self):
        monitor.collect(self.env)
        self.set_directors("Вера", "Борис")
        monitor.collect(self.env)
        with patch.object(monitor, "delivery_is_open", return_value=False):
            self.assertTrue(monitor.deliver(self.env))
        self.send.assert_not_called()

        monitor.collect(self.env)
        with patch.object(monitor, "delivery_is_open", return_value=True):
            self.assertTrue(monitor.deliver(self.env))
            self.assertTrue(monitor.deliver(self.env))
        self.send.assert_called_once()
        message = self.send.call_args.args[0]
        self.assertIn("было «Анна» → стало «Вера»", message)
        self.assertNotIn("ФЛЕКСОПРИНТ", message)
        self.assertNotIn(monitor.PENDING_KEY, monitor.load_state())

    def test_only_unconfirmed_messages_are_retried(self):
        monitor.save_state({monitor.PENDING_KEY: ["Первая часть", "Вторая часть"]})
        self.send.side_effect = [True, False, True]
        with patch.object(monitor, "delivery_is_open", return_value=True):
            self.assertFalse(monitor.deliver(self.env))
            self.assertEqual(monitor.load_state()[monitor.PENDING_KEY], ["Вторая часть"])
            self.assertTrue(monitor.deliver(self.env))
        self.assertEqual([call.args[0] for call in self.send.call_args_list],
                         ["Первая часть", "Вторая часть", "Вторая часть"])
        self.assertNotIn(monitor.PENDING_KEY, monitor.load_state())

    def test_baseline_preserves_pending_delivery(self):
        monitor.save_state({self.inn: {"director": "Вера"}, monitor.PENDING_KEY: ["Событие"]})
        monitor.collect(self.env, baseline=True)
        self.assertEqual(monitor.load_state()[monitor.PENDING_KEY], ["Событие"])
        self.assertEqual(monitor.load_state()[self.inn]["director"], "Анна")
        self.send.assert_not_called()

    def test_contract_and_financial_changes_trigger_without_egrul_change(self):
        old_contract = {"registry_number": "123", "link": "", "price": 0}
        new_contract = {"registry_number": "456", "link": "", "price": 100}
        self.financials.side_effect = lambda inn: (
            {"year": 2024, "revenue": 2000, "profit": 10} if inn == self.inn else None
        )
        self.tenders.side_effect = lambda name, inn: [old_contract] if inn == self.inn else []
        monitor.collect(self.env)
        self.assertNotIn(monitor.PENDING_KEY, monitor.load_state())

        self.financials.side_effect = lambda inn: (
            {"year": 2025, "revenue": 3000, "profit": 10} if inn == self.inn else None
        )
        self.tenders.side_effect = lambda name, inn: [new_contract] if inn == self.inn else []
        monitor.collect(self.env)
        pending = monitor.load_state()[monitor.PENDING_KEY]
        self.assertEqual(len(pending), 1)
        self.assertIn("было «2024» → стало «2025»", pending[0])
        self.assertIn("было «2 000 ₽» → стало «3 000 ₽»", pending[0])
        self.assertIn("Новый госконтракт: «№ 456 · 100 ₽»", pending[0])
        self.assertNotIn("№ 123", pending[0])

        self.financials.side_effect = lambda inn: None
        self.tenders.side_effect = lambda name, inn: None
        monitor.collect(self.env)
        self.assertEqual(monitor.load_state()[monitor.PENDING_KEY], pending)
        self.tenders.side_effect = lambda name, inn: [old_contract, new_contract] if inn == self.inn else []
        monitor.collect(self.env)
        self.assertEqual(monitor.load_state()[monitor.PENDING_KEY], pending)

    def test_missing_fields_do_not_reset_previous_snapshot(self):
        monitor.collect(self.env)
        self.set_directors("", "Борис")
        monitor.collect(self.env)
        self.assertEqual(monitor.load_state()[self.inn]["director"], "Анна")
        self.set_directors("Анна", "Борис")
        monitor.collect(self.env)
        self.assertNotIn(monitor.PENDING_KEY, monitor.load_state())

    def test_delivery_uses_krasnoyarsk_weekdays_and_hours(self):
        for time, expected in (
            ("2026-12-14T01:59:59+00:00", False),
            ("2026-12-14T02:00:00+00:00", True),
            ("2026-12-14T10:59:59+00:00", True),
            ("2026-12-14T11:00:00+00:00", False),
            ("2026-12-14T18:57:00+00:00", False),
            ("2026-12-19T02:30:00+00:00", False),
        ):
            with self.subTest(time=time):
                self.assertEqual(monitor.delivery_is_open(dt.datetime.fromisoformat(time)), expected)

    def test_long_digest_is_split_without_exceeding_telegram_limit(self):
        long_title = "📋" * 6000
        messages = monitor.split_digest([long_title, "Второй конкурент"])
        self.assertGreater(len(messages), 1)
        self.assertTrue(all(len(message.encode("utf-16-le")) // 2 <= 4096 for message in messages))
        self.assertEqual(sum(message.count("📋") for message in messages), len(long_title))
        self.assertIn("Второй конкурент", messages[-1])


class FinancialSourceTests(unittest.TestCase):
    @patch.object(monitor.requests, "get")
    def test_uses_exact_inn_latest_annual_report_and_converts_to_rubles(self, get):
        get.return_value.json.side_effect = [
            {"content": [{"id": 1, "inn": "another"}, {"id": 2, "inn": "<strong>123</strong>"}]},
            [
                {"period": "2024", "typeCorrections": [{"type": 12, "correction": {
                    "financialResult": {"current2110": 1, "current2400": 2}
                }}]},
                {"period": "2025", "typeCorrections": [{"type": 6}, {"type": 12, "correction": {
                    "financialResult": {"current2110": 8356, "current2400": 0}
                }}]},
            ],
        ]
        self.assertEqual(monitor.fetch_financials("123"), {"year": 2025, "revenue": 8356000, "profit": 0})
        self.assertTrue(get.call_args.args[0].endswith("/organizations/2/bfo/"))


if __name__ == "__main__":
    unittest.main()

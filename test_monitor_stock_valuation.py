import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

import monitor_stock_valuation as m


class TestStockMonitorPureLogic(unittest.TestCase):
    # --- B2: 分红 TTM 去重与时效 ---
    def test_ttm_annual_plus_interim_with_cross_year_dedup(self):
        ref = pd.Timestamp("2026-12-25")
        records = [
            (pd.Timestamp("2025-12-11"), "2025-06-30", "regular", 0.18, "r1"),
            (pd.Timestamp("2026-07-13"), "2025-12-31", "regular", 0.20, "r2"),
            (pd.Timestamp("2026-12-14"), "2026-06-30", "regular", 0.21, "r3"),
        ]
        dps = m.compute_ttm_dps_from_records(records, ref)
        self.assertAlmostEqual(dps, 0.41, places=6)

    def test_ttm_special_dividend_kept(self):
        ref = pd.Timestamp("2026-12-25")
        records = [
            (pd.Timestamp("2026-07-10"), "2025-12-31", "regular", 1.00, "r1"),
            (pd.Timestamp("2026-07-10"), "2025-12-31", "special", 0.50, "r2"),
        ]
        dps = m.compute_ttm_dps_from_records(records, ref)
        self.assertAlmostEqual(dps, 1.50, places=6)

    def test_ttm_same_day_same_amount_distinct_events_kept(self):
        ref = pd.Timestamp("2026-12-25")
        # 同日同额、但不同事件（不同报告期或不同 plan_type），不得误合并
        records_distinct = [
            (pd.Timestamp("2026-07-10"), "2025-12-31", "regular", 0.50, "r1"),
            (pd.Timestamp("2026-07-10"), "2026-03-31", "regular", 0.50, "r2"),
        ]
        self.assertAlmostEqual(m.compute_ttm_dps_from_records(records_distinct, ref), 1.00, places=6)

        # 缺报告期的同日同额两条原始事件也不得误合并
        records_no_period = [
            (pd.Timestamp("2026-07-10"), None, "regular", 0.50, "fb_1"),
            (pd.Timestamp("2026-07-10"), None, "regular", 0.50, "fb_2"),
        ]
        self.assertAlmostEqual(m.compute_ttm_dps_from_records(records_no_period, ref), 1.00, places=6)

        # 同一报告期与类型的金额修订记录则应去重保留较新一条
        records_revised = [
            (pd.Timestamp("2026-07-08"), "2025-12-31", "regular", 0.48, "r1"),
            (pd.Timestamp("2026-07-10"), "2025-12-31", "regular", 0.52, "r2"),
        ]
        self.assertAlmostEqual(m.compute_ttm_dps_from_records(records_revised, ref), 0.52, places=6)

    def test_ttm_stopped_over_410_days_returns_none(self):
        ref = pd.Timestamp("2026-12-25")
        # 距今 450 天（原 550 天兜底会被误算，现应严格返回 None）
        ev = ref - pd.Timedelta(days=450)
        records = [(ev, "2025-06-30", "regular", 1.20, "r1")]
        self.assertIsNone(m.compute_ttm_dps_from_records(records, ref))

    # --- P0-5, B1, B3: 分位计算、历史密度/缺口、股息分位窗口 ---
    def test_percentile_negative_or_zero_current_returns_none(self):
        self.assertIsNone(m.percentile_of_current(pd.Series([10.0, 12.0, -5.0])))
        self.assertIsNone(m.percentile_of_current(pd.Series([10.0, 12.0, 0.0])))
        self.assertAlmostEqual(m.percentile_of_current(pd.Series([10.0, 20.0, 30.0, 15.0])), 0.5, places=6)

    def test_history_sufficiency_short_span_and_sparse(self):
        dates_short = pd.date_range("2025-01-01", periods=100, freq="5D").strftime("%Y%m%d")
        df_short = pd.DataFrame({"trade_date": dates_short, "pb": [1.0] * len(dates_short), "pe_ttm": [10.0] * len(dates_short)})
        ok, span, _, _, reason = m.assess_valuation_history_sufficiency(df_short, "PB为主")
        self.assertFalse(ok)
        self.assertLess(span, 3.0)
        self.assertIn("历史样本不足", reason)

        # 跨度 10 年但只有 50 条稀疏记录
        dates_sparse = pd.date_range("2016-12-01", "2026-12-01", periods=50).strftime("%Y%m%d")
        df_sparse = pd.DataFrame({"trade_date": dates_sparse, "pb": [1.0] * 50, "pe_ttm": [10.0] * 50})
        ok_s, _, cnt_s, _, reason_s = m.assess_valuation_history_sufficiency(df_sparse, "PB为主")
        self.assertFalse(ok_s)
        self.assertEqual(cnt_s, 50)
        self.assertIn("历史样本不足", reason_s)

    def test_history_sufficiency_10y_span_with_5y_gap_blocked(self):
        part1 = pd.date_range("2016-12-01", "2019-01-01", freq="15D")
        part2 = pd.date_range("2024-02-01", "2026-12-01", freq="15D")
        all_dates = list(part1) + list(part2)
        df_gap = pd.DataFrame(
            {
                "trade_date": [d.strftime("%Y%m%d") for d in all_dates],
                "pb": [1.0] * len(all_dates),
                "pe_ttm": [10.0] * len(all_dates),
            }
        )
        ok, span, _, max_gap, reason = m.assess_valuation_history_sufficiency(df_gap, "PB为主")
        self.assertFalse(ok)
        self.assertGreaterEqual(span, 9.5)
        self.assertGreater(max_gap, 1500)
        self.assertIn("缺口", reason)

    def test_dividend_yield_stats_truncated_span_annotation(self):
        ref_today = pd.Timestamp("2026-12-25").date()
        # 5 年窗口（应有效但标注 5.0 年而非 10 年）
        dates = pd.date_range("2021-12-01", "2026-12-24", freq="B")
        price_df = pd.DataFrame({"TRADE_DATE": dates, "CLOSE_PRICE": [10.0] * len(dates)})
        div_dates = pd.date_range("2021-07-01", "2026-07-01", freq="365D")
        records = [(d, f"{d.year-1}-12-31", "regular", 0.50, f"r{i}") for i, d in enumerate(div_dates)]
        pct, median, start_s, end_s, cnt, span = m.calculate_dividend_yield_stats(
            price_df, records, current_yield=0.05, ref_today=ref_today
        )
        self.assertIsNotNone(pct)
        self.assertIsNotNone(median)
        self.assertEqual(end_s, "20261224")
        self.assertGreater(cnt, 200)
        self.assertLess(span, 9.5)
        _, _, div_hist_desc, _, _ = m.evaluate_dividend_quality(5, 0.5, pct, median, True, div_yield_span_years=span)
        self.assertIn(f"自身近{span:.1f}年分位", div_hist_desc)
        self.assertNotIn("近10年分位", div_hist_desc)

        # 截断且终点过旧（例如停在 2020 年）应返回空值
        old_dates = pd.date_range("2018-01-01", "2020-12-31", freq="B")
        old_df = pd.DataFrame({"TRADE_DATE": old_dates, "CLOSE_PRICE": [10.0] * len(old_dates)})
        old_records = [(pd.Timestamp(f"{y}-07-01"), f"{y-1}-12-31", "regular", 0.5, f"o{y}") for y in range(2018, 2021)]
        pct_old, _, _, end_old, _, _ = m.calculate_dividend_yield_stats(
            old_df, old_records, current_yield=0.05, ref_today=ref_today
        )
        self.assertIsNone(pct_old)
        self.assertEqual(end_old, "20201231")

    # --- C4: 目标价测算与阈值文案联动 ---
    def test_target_price_both_legs_and_missing_leg_labels(self):
        self.assertEqual(m.compute_target_entry_price("strict", 12.0, 10.0), (10.0, "双达标临界价"))
        self.assertEqual(m.compute_target_entry_price("strict", None, 10.0), (10.0, "仅按估值测算"))
        self.assertEqual(m.compute_target_entry_price("strict", 12.0, None), (12.0, "仅按股息率测算"))
        self.assertEqual(m.compute_target_entry_price("strict", None, None), (None, "无法测算"))
        self.assertEqual(m.compute_target_entry_price("loose", 12.0, 10.0), (10.0, "仅按估值测算(宽松模式)"))

    def test_custom_thresholds_reflected_in_copy_and_non_chasing_text(self):
        cfg = {
            "alerts": {"lookback_years": 8, "percentile_threshold": 0.15},
            "strategy": {"mode": "strict", "dividend_yield_threshold": 0.055},
        }
        summary = pd.DataFrame(
            [
                {
                    "display_name": "测试银行",
                    "symbol_code": "600001",
                    "industry": "银行",
                    "primary_indicator": "PB为主，股息率补充，PE辅助",
                    "price_trade_date": "20261224",
                    "latest_trade_date": "20261224",
                    "data_status": "正常",
                    "current_price": 10.0,
                    "pe_ttm": 6.0,
                    "pe_ttm_10y_percentile": 0.1,
                    "pb": 0.7,
                    "pb_10y_percentile": 0.1,
                    "dividend_yield": 0.06,
                    "dividend_ttm": 0.6,
                    "consecutive_dividend_years": 12,
                    "dividend_payout_ratio": 0.36,
                    "dividend_payout_desc": "36.0% (💎 黄金区间)",
                    "dividend_hist_desc": "自身近8.0年分位 80.0%",
                    "dividend_quality_label": "ok",
                    "is_dividend_trap": False,
                    "is_watch_candidate": True,
                    "target_entry_price": 10.5,
                    "target_price_basis": "双达标临界价",
                    "price_gap_pct": 0.05,
                    "bottleneck_reason": "",
                },
                {
                    "display_name": "缺腿标的",
                    "symbol_code": "600002",
                    "industry": "电力",
                    "primary_indicator": "PE为主，股息率补充，PB辅助",
                    "price_trade_date": "20261224",
                    "latest_trade_date": "20261224",
                    "data_status": "正常",
                    "current_price": 12.0,
                    "pe_ttm": 15.0,
                    "pe_ttm_10y_percentile": 0.5,
                    "pb": 1.8,
                    "pb_10y_percentile": 0.5,
                    "dividend_yield": None,
                    "dividend_ttm": None,
                    "consecutive_dividend_years": 0,
                    "dividend_payout_ratio": None,
                    "dividend_payout_desc": "待测算",
                    "dividend_hist_desc": "自身历史分位待测",
                    "dividend_quality_label": "⚪ 分红数据不足（待核实）",
                    "is_dividend_trap": False,
                    "is_watch_candidate": False,
                    "target_entry_price": 9.5,
                    "target_price_basis": "仅按估值测算",
                    "price_gap_pct": -0.208,
                    "bottleneck_reason": "估值分位(50.0%)与股息率(无)均未达标(需≤15%且≥5.5%)",
                },
            ]
        )
        html_out, text_out, _ = m.render_email_content(cfg, summary, 1)
        self.assertIn("近 8 年分位 ≤ 15%", html_out)
        self.assertIn("5.5%", text_out)
        self.assertIn("现价已低于双达标临界价 10.50 元", html_out)
        self.assertIn("仅按估值测算", html_out)
        self.assertIn("仅按估值测算", text_out)

    # --- B5: 股票池错码跳过 + 重复去重 + 三处告警 ---
    def test_pool_duplicate_and_name_mismatch_skips_and_warns_all_outputs(self):
        basic = pd.DataFrame(
            [
                {"symbol_code": "600036", "display_name": "招商银行"},
                {"symbol_code": "600035", "display_name": "楚天高速"},
            ]
        )
        pool_rows = [
            ("招商银行", "600035", "600035 招商银行"),
            ("招商银行", "600036", "600036 招商银行"),
            ("招商银行", "600036", "600036 招商银行"),
        ]
        resolved, warnings = m.resolve_symbols(pool_rows, basic)
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0].symbol_code, "600036")
        self.assertTrue(resolved[0].is_deduplicated)
        self.assertEqual(len(warnings), 2)
        self.assertTrue(any("楚天高速" in w and "已跳过" in w for w in warnings))
        self.assertTrue(any("重复代码去重" in w for w in warnings))

        summary = pd.DataFrame([{"display_name": "招商银行", "symbol_code": "600036", "is_watch_candidate": False}])
        with tempfile.TemporaryDirectory() as tmp:
            _, html_path, _ = m.save_reports(summary, Path(tmp), 0.2, 0.045, "strict", pool_warnings=warnings)
            report_html = html_path.read_text(encoding="utf-8")
            self.assertIn("股票池校验提醒", report_html)
            self.assertIn("楚天高速", report_html)

        email_html, email_text, _ = m.render_email_content(
            {"alerts": {"percentile_threshold": 0.2}, "strategy": {"dividend_yield_threshold": 0.045, "mode": "strict"}},
            summary,
            0,
            pool_warnings=warnings,
        )
        self.assertIn("股票池校验提醒", email_html)
        self.assertIn("楚天高速", email_text)

    # --- B4: 水温计部分字段合并与空值渲染 ---
    def test_thermometer_partial_live_close_preserves_cached_pe_and_timestamp(self):
        cached = (
            5000.0,  # close_price
            8.5,     # pe_ttm
            0.42,    # pe_10y_percentile
            0.045,   # dividend_yield
            42.0,    # temperature
            "old",   # eval_text
            "2026-12-20T10:00:00",  # updated_at
            "2026-12-20T10:00:00",  # close_updated_at
            "2026-12-20T10:00:00",  # pe_updated_at
            "2026-12-20T10:00:00",  # div_updated_at
        )
        t, any_live, upsert_tuple = m.merge_index_thermometer_fields(
            "000922", "中证红利", 5123.0, None, None, None, cached, "2026-12-25T13:00:00"
        )
        self.assertTrue(any_live)
        self.assertEqual(t.close_price, 5123.0)
        self.assertEqual(t.close_updated_at, "2026-12-25T13:00:00")
        self.assertEqual(t.pe_ttm, 8.5)
        self.assertEqual(t.temperature, 42.0)
        self.assertTrue(t.pe_is_cached)
        self.assertEqual(t.pe_updated_at, "2026-12-20T10:00:00")
        self.assertTrue(t.div_is_cached)
        self.assertEqual(t.div_updated_at, "2026-12-20T10:00:00")
        self.assertEqual(upsert_tuple[10], "2026-12-20T10:00:00")

        html_out, text_out, _ = m.render_email_content(
            {"alerts": {"percentile_threshold": 0.2}, "strategy": {"dividend_yield_threshold": 0.045, "mode": "strict"}},
            pd.DataFrame(),
            0,
            thermometers=[t],
        )
        self.assertIn("PE缓存于 2026-12-20T10:00:00", text_out)
        self.assertIn("PE缓存(2026-12-20T10:00:00)", html_out)

    def test_thermometer_all_null_renders_safely(self):
        t, any_live, _ = m.merge_index_thermometer_fields(
            "000300", "沪深300", None, None, None, None, None, "2026-12-25T13:00:00"
        )
        self.assertFalse(any_live)
        html_out, text_out, _ = m.render_email_content(
            {"alerts": {"percentile_threshold": 0.2}, "strategy": {"dividend_yield_threshold": 0.045, "mode": "strict"}},
            pd.DataFrame(),
            0,
            thermometers=[t],
        )
        self.assertIn("暂缺", html_out)
        self.assertIn("暂缺", text_out)

    # --- D1, C2, A3, C1: 配置校验、跨源偏差、无日期保护、锁与幂等 ---
    def test_validate_config_lists_exact_missing_env_names(self):
        cfg = {
            "alerts": {"percentile_threshold": 0.2, "lookback_years": 10},
            "strategy": {"mode": "strict", "dividend_yield_threshold": 0.045},
            "email": {
                "enabled": True,
                "smtp_host": "smtp.qq.com",
                "smtp_port": 465,
                "address_env": "STOCK_MONITOR_EMAIL_ADDR",
                "to_addrs_env": "STOCK_MONITOR_EMAIL_TO",
                "password_env": "STOCK_MONITOR_EMAIL_PASSWORD",
            },
        }
        with self.assertRaises(m.ConfigError) as ctx:
            m.validate_config(cfg, skip_email=False)
        msg = str(ctx.exception)
        self.assertIn("STOCK_MONITOR_EMAIL_ADDR", msg)
        self.assertIn("STOCK_MONITOR_EMAIL_PASSWORD", msg)

    def test_cross_source_price_deviation_and_missing_date_rejected(self):
        self.assertTrue(m.is_price_within_reference(11.0, 10.0, 0.25))
        self.assertFalse(m.is_price_within_reference(15.0, 10.0, 0.25))

        with mock.patch.object(m, "fetch_recent_reference_close", return_value=(10.0, "20261224", "tencent")):
            # 新浪错价 15.0（偏差 50%）应被丢弃，改用腾讯 10.0
            p, d, src = m.fetch_current_price("600036", batch_quotes={"600036": (15.0, "20261225")})
            self.assertEqual((p, d, src), (10.0, "20261224", "tencent"))
            # 新浪无日期应被丢弃，改用腾讯 10.0
            p2, d2, src2 = m.fetch_current_price("600036", batch_quotes={"600036": (10.1, "")})
            self.assertEqual((p2, d2, src2), (10.0, "20261224", "tencent"))

    def test_run_lock_blocks_second_instance(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "monitor.lock"
            with m.RunLock(lock_path):
                with self.assertRaises(m.LockBusyError):
                    with m.RunLock(lock_path):
                        pass

    def test_email_idempotency_fingerprint_and_skip_email(self):
        fp1 = m.compute_email_fingerprint("2026-12-25", ["600036", "601006"], "strict")
        fp2 = m.compute_email_fingerprint("2026-12-25", ["601006", "600036"], "strict")
        fp3 = m.compute_email_fingerprint("2026-12-26", ["600036", "601006"], "strict")
        self.assertEqual(fp1, fp2)
        self.assertNotEqual(fp1, fp3)

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "email_state.json"
            m.save_email_state(state_path, {"last_sent_fingerprint": fp1})
            self.assertEqual(m.load_email_state(state_path).get("last_sent_fingerprint"), fp1)


if __name__ == "__main__":
    unittest.main()

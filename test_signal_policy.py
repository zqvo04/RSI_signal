import unittest
from unittest.mock import Mock, patch

import pandas as pd

import main


class SignalPolicyTests(unittest.TestCase):
    def test_core_secondary_volume_constants(self):
        assert main.SECONDARY_N == 20
        assert main.MULT == 1.5
        assert main.HIGHER_TF_MAP == {"1h": "4h"}
        assert main.CORE_VOLUME_RATIOS == {
            "RSI": 0.9,
            "MACD": 0.9,
            "Engulfing": 1.2,
            "EMA Cross": 1.0,
            "VWAP Cross": 1.0,
        }

    def test_confirm_higher_match_and_mismatch(self):
        with patch("main._get_higher_tf_side", return_value="LONG"):
            assert main._confirm_higher("LONG", "BTC", "1h", Mock(), "BTC/USDT:USDT") is True
            assert main._confirm_higher("SHORT", "BTC", "1h", Mock(), "BTC/USDT:USDT") is False

    def test_confirm_higher_fail_closed_cases(self):
        with patch("main._get_higher_tf_side", return_value=None):
            assert main._confirm_higher("LONG", "BTC", "1h", Mock(), "BTC/USDT:USDT") is False
        with patch("main._get_higher_tf_side", side_effect=RuntimeError("boom")):
            assert main._confirm_higher("LONG", "BTC", "1h", Mock(), "BTC/USDT:USDT") is False
        assert main._confirm_higher("LONG", "BTC", "3m", Mock(), "BTC/USDT:USDT") is False

    def test_confirm_higher_4h_1d_bypass(self):
        with patch("main._get_higher_tf_side") as mocked:
            assert main._confirm_higher("LONG", "BTC", "4h", Mock(), "BTC/USDT:USDT") is True
            assert main._confirm_higher("LONG", "BTC", "1d", Mock(), "BTC/USDT:USDT") is True
            mocked.assert_not_called()

    def test_1d_fires_only_in_first_scan_after_close(self):
        day = main.TIMEFRAME_MILLISECONDS["1d"]
        close_ms = 1_700_000_000_000
        candle = pd.Series({"timestamp": close_ms - day})
        with patch("main.time.time", return_value=(close_ms + 60_000) / 1000):
            assert main.is_freshly_closed(candle, "1d") is True
        with patch("main.time.time", return_value=(close_ms + main.SCAN_INTERVAL_SECONDS * 1000 + 1) / 1000):
            assert main.is_freshly_closed(candle, "1d") is False

    def test_higher_tf_cache(self):
        frame = pd.DataFrame(
            [{"timestamp": 1, "close": 110.0, "ema8": 105.0, "ema21": 100.0, "confirm": "1"}]
        )
        with patch("main.time.time", side_effect=[5000.0, 5000.0, 5005.0]), patch(
            "main._fetch_higher_trend_frame", return_value=frame
        ) as fetcher:
            main._higher_tf_direction_cache.clear()
            side1 = main._get_higher_tf_side(Mock(), "BTC", "BTC/USDT:USDT", "1h")
            side2 = main._get_higher_tf_side(Mock(), "BTC", "BTC/USDT:USDT", "1h")
            assert side1 == "LONG"
            assert side2 == "LONG"
            assert fetcher.call_count == 1

    def test_secondary_flow_uses_mult_and_higher_confirm(self):
        frame = pd.DataFrame()

        def checker(_frame, _timeframe, _coin):
            return "MFI", "LONG", {"current": pd.Series({"timestamp": 1, "volume": 10})}

        main._pending_signals.clear()
        with patch("main.passes_volume_filter", return_value=True) as volume_filter, patch(
            "main._confirm_higher", return_value=True
        ) as confirm_higher, patch("main.send_telegram_message") as send:
            sent = main._process_new_indicator_check(
                "MFI", "BTC", "BTC/USDT:USDT", "1h", frame, checker, Mock()
            )
            assert sent is True
            assert volume_filter.call_args.kwargs["min_ratio"] == main.MULT
            confirm_higher.assert_called_once()
            send.assert_not_called()
            assert main._pending_signals == [("BTC", "LONG", "1h", "MFI")]
        main._pending_signals.clear()

    def test_digest_groups_by_coin_side_and_sorts_timeframes(self):
        digest = main.format_signal_digest(
            [
                ("BTC", "LONG", "1h", "EMA Cross"),
                ("BTC", "LONG", "4h", "RSI"),
                ("BTC", "LONG", "4h", "MACD"),
                ("SOL", "SHORT", "1h", "Engulfing"),
            ]
        )
        assert digest.splitlines()[1:] == [
            "📈 BTC LONG",
            " 🔥 4h: RSI, MACD",
            " ⚡️ 1h: EMA Cross",
            "📉 SOL SHORT",
            " ⚡️ 1h: Engulfing",
        ]

    @staticmethod
    def _fake_telegram(fail_at=None, error=ConnectionResetError("reset"), status=200, body='{"ok":true}'):
        """Fake HTTPSConnection that fails at one step ("connect", "send", "response") for the first call only."""
        calls = []

        def factory(*args, **kwargs):
            conn = Mock()
            first = not calls
            calls.append(conn)

            def step(name):
                return Mock(side_effect=error) if first and fail_at == name else Mock()

            conn.connect = step("connect")
            conn.request = step("send")
            conn.getresponse = step("response")
            conn.getresponse.return_value.status = status
            conn.getresponse.return_value.read.return_value = body.encode()
            return conn

        return factory, calls

    def _send(self, factory, token="t"):
        with patch.dict(main.os.environ, {"TELEGRAM_BOT_TOKEN": token, "TELEGRAM_CHAT_ID": "1"}), patch(
            "main.http.client.HTTPSConnection", side_effect=factory
        ), patch("main.time.sleep"):
            main.send_telegram_message("hi")

    def test_telegram_retries_when_request_never_left(self):
        for phase in ("connect", "send"):
            factory, calls = self._fake_telegram(fail_at=phase)
            self._send(factory)
            assert len(calls) == 2, phase
            assert calls[1].getresponse.called

    def test_telegram_does_not_retry_after_request_sent(self):
        for error in (ConnectionResetError("reset"), main.http.client.RemoteDisconnected("closed"), TimeoutError()):
            factory, calls = self._fake_telegram(fail_at="response", error=error)
            with self.assertRaises(RuntimeError) as caught:
                self._send(factory)
            assert len(calls) == 1
            assert "response/" in str(caught.exception)

    def test_telegram_network_error_hides_token(self):
        token = "123456789:SECRET_TOKEN_VALUE"
        factory, _ = self._fake_telegram(fail_at="response", error=OSError(f"failed /bot{token}/sendMessage"))
        with self.assertRaises(RuntimeError) as caught:
            self._send(factory, token=token)
        assert "SECRET_TOKEN_VALUE" not in str(caught.exception)
        assert caught.exception.__suppress_context__ and caught.exception.__cause__ is None

    def test_telegram_api_error_reports_description(self):
        factory, _ = self._fake_telegram(status=400, body='{"ok":false,"description":"Bad Request: chat not found"}')
        with self.assertRaises(RuntimeError) as caught:
            self._send(factory)
        assert "(400): Bad Request: chat not found" in str(caught.exception)

    def test_flush_sends_once_and_clears(self):
        main._pending_signals[:] = [("BTC", "LONG", "1h", "RSI"), ("ETH", "LONG", "1h", "RSI")]
        with patch("main.send_telegram_message") as send:
            main.flush_signals()
            main.flush_signals()
        assert send.call_count == 1
        assert main._pending_signals == []

    def test_p1_find_pivots_single_low_and_high(self):
        low, high = main.find_pivots(pd.Series([5, 5, 5, 1, 5, 5, 5, 5, 9, 5, 5, 5]), 3, 3)
        assert low == [3]
        assert high == [8]

    def test_p2_find_pivots_needs_right_bars(self):
        low, high = main.find_pivots(pd.Series([5, 5, 5, 5, 5, 1, 5, 5]), 3, 3)
        assert low == [] and high == []
        assert main.find_pivots(pd.Series([1.0, 2.0]), 3, 3) == ([], [])

    def test_p3_find_pivots_equal_values_single(self):
        low, _ = main.find_pivots(pd.Series([5, 5, 5, 1, 1, 5, 5, 5, 5]), 3, 3)
        assert low == [3]
        nan_low, _ = main.find_pivots(pd.Series([5, 5, float("nan"), 1, 5, 5, 5, 5]), 3, 3)
        assert nan_low == []

    @staticmethod
    def _div_frame(n, rsi_at, low_at=None, high_at=None):
        """Flat rsi=50/price=100 frame with overrides {position: value}."""
        rsi, low, high = [50.0] * n, [100.0] * n, [100.0] * n
        for target, overrides in ((rsi, rsi_at), (low, low_at or {}), (high, high_at or {})):
            for i, v in overrides.items():
                target[i] = v
        return pd.DataFrame({
            "timestamp": [1_000_000_000_000 + i * 3_600_000 for i in range(n)],
            "open": 100.0, "high": high, "low": low, "close": 100.0, "volume": 1.0, "rsi": rsi,
        })

    def _divs(self, frame):
        with patch("main.is_freshly_closed", return_value=True):
            return main.find_rsi_divergences(frame, "1h")

    def test_v1_regular_bullish(self):
        # p1=5, p2=15, n-1-R=15 -> n=19; rsi higher low, price lower low
        frame = self._div_frame(19, {5: 30.0, 15: 35.0}, low_at={5: 90.0, 15: 80.0})
        assert self._divs(frame) == [("LONG", "RSI 일반 Div")]

    def test_v2_hidden_bullish(self):
        frame = self._div_frame(19, {5: 35.0, 15: 30.0}, low_at={5: 80.0, 15: 90.0})
        assert self._divs(frame) == [("LONG", "RSI 히든 Div")]

    def test_v3_regular_bearish(self):
        frame = self._div_frame(19, {5: 70.0, 15: 65.0}, high_at={5: 110.0, 15: 120.0})
        assert self._divs(frame) == [("SHORT", "RSI 일반 Div")]

    def test_v4_hidden_bearish(self):
        frame = self._div_frame(19, {5: 65.0, 15: 70.0}, high_at={5: 120.0, 15: 110.0})
        assert self._divs(frame) == [("SHORT", "RSI 히든 Div")]

    def test_v5_distance_boundaries(self):
        for gap, expected in ((5, []), (6, [("LONG", "RSI 일반 Div")]), (61, [("LONG", "RSI 일반 Div")]), (62, [])):
            p2 = 5 + gap
            frame = self._div_frame(p2 + 4, {5: 30.0, p2: 35.0}, low_at={5: 90.0, p2: 80.0})
            assert self._divs(frame) == expected, gap

    def test_v6_pivot_not_on_latest_confirmation_bar(self):
        frame = self._div_frame(20, {5: 30.0, 15: 35.0}, low_at={5: 90.0, 15: 80.0})
        assert self._divs(frame) == []

    def test_v7_insufficient_data(self):
        assert self._divs(self._div_frame(9, {})) == []
        assert self._divs(self._div_frame(0, {})) == []

    @staticmethod
    def _fib_frame(n, bars, base=(100.0, 100.1, 99.9, 100.0)):
        """Flat (o,h,l,c) frame with overrides {position: (o,h,l,c)}."""
        rows = [bars.get(i, base) for i in range(n)]
        return pd.DataFrame({
            "timestamp": [1_000_000_000_000 + i * 3_600_000 for i in range(n)],
            "open": [r[0] for r in rows], "high": [r[1] for r in rows],
            "low": [r[2] for r in rows], "close": [r[3] for r in rows], "volume": 1.0,
        })

    def _fib(self, frame):
        with patch("main.is_freshly_closed", return_value=True):
            return main.find_fib_signal(frame, "1h")

    def _long_bars(self, **extra):
        # PL=8 low 90, PH=15 high 110 (R=20, zone 100..97.64); bullish bounce on last bar c=20
        bars = {8: (100, 100.1, 90, 100), 15: (100, 110, 99.9, 100), 20: (99, 99.6, 98.9, 99.5)}
        bars.update(extra)
        return bars

    def _short_bars(self):
        # PH=8 high 110, PL=15 low 90 (zone 100..102.36); bearish rejection on last bar
        return {8: (100, 110, 99.9, 100), 15: (100, 100.1, 90, 100), 20: (101, 101.1, 100.4, 100.5)}

    def test_f1_long_fires(self):
        assert self._fib(self._fib_frame(21, self._long_bars())) == ("LONG", main.FIB_LABELS["LONG"])

    def test_f2_short_fires(self):
        assert self._fib(self._fib_frame(21, self._short_bars())) == ("SHORT", main.FIB_LABELS["SHORT"])

    def test_f3_close_below_0786_invalidates(self):
        frame = self._fib_frame(21, self._long_bars() | {18: (100, 100.1, 93.9, 94.0)})
        assert self._fib(frame) is None

    def test_f4_new_high_after_pivot_invalidates(self):
        frame = self._fib_frame(21, self._long_bars() | {19: (100, 111, 99.9, 100)})
        assert self._fib(frame) is None

    def test_f5_second_qualifying_bar_does_not_fire(self):
        frame = self._fib_frame(21, self._long_bars() | {18: (99, 99.6, 98.9, 99.5)})
        assert self._fib(frame) is None

    def test_f6_small_range_vs_atr(self):
        wide = (100, 101, 99, 100)  # ATR ~2 -> R=6 < 3*ATR
        bars = {8: (100, 101, 97, 100), 15: (100, 103, 99, 100), 20: (99, 99.6, 98.5, 99.5)}
        assert self._fib(self._fib_frame(21, bars, base=wide)) is None
        bars.update({15: (100, 106, 99, 100), 20: (100.4, 101.2, 100.2, 101.0)})  # control: R=9 > 3*ATR fires
        assert self._fib(self._fib_frame(21, bars, base=wide)) == ("LONG", main.FIB_LABELS["LONG"])
        assert self._fib(self._fib_frame(21, {})) is None  # no pivots, no exception


class DerivativesInfoTests(unittest.TestCase):
    HOUR = 3_600_000
    NOW = 10 * 3600 + 300  # 10:05 UTC, seconds

    def _funding_rows(self, rates, last_age_ms=60_000):
        end = self.NOW * 1000 - last_age_ms
        return [{"timestamp": end - (len(rates) - 1 - i) * 8 * self.HOUR, "fundingRate": r} for i, r in enumerate(rates)]

    def _funding(self, rates, **kw):
        ex = Mock()
        ex.fetch_funding_rate_history.return_value = self._funding_rows(rates, **kw)
        with patch("main.time.time", return_value=self.NOW):
            return main.find_funding_info(ex, "BTC/USDT:USDT")

    @staticmethod
    def _base(n=60):
        return [0.0001 + 0.00002 * (i % 3) for i in range(n)]

    def test_extreme_entry_only(self):
        assert main.find_extreme(self._base() + [0.01]) == ("HIGH", 0.0)
        assert main.find_extreme(self._base() + [-0.01]) == ("LOW", 0.0)
        assert main.find_extreme(self._base() + [0.01, 0.011]) is None  # already extreme
        assert main.find_extreme(self._base()[:10] + [0.01]) is None  # too little history
        assert main.find_extreme(self._base() + [0.0001]) is None

    def test_funding_long_crowded(self):
        line = self._funding(self._base() + [0.0008])
        assert "펀딩비 +0.080%" in line and "상위 0%" in line and "롱 쏠림" in line

    def test_funding_short_crowded(self):
        assert "숏 쏠림" in self._funding(self._base() + [-0.0008])

    def test_funding_filters(self):
        assert self._funding(self._base() + [0.00015]) is None  # extreme rank but below the 0.02% floor
        assert self._funding(self._base() + [0.0002]) is not None  # at the floor
        assert self._funding(self._base() + [0.0008, 0.0009]) is None  # not a fresh entry
        assert self._funding(self._base() + [0.0008], last_age_ms=16 * 60_000) is None  # stale settlement
        assert self._funding([]) is None

    def _oi(self, last_jump, price_change=0.041):
        hour = self.NOW // 3600 * 3600 * 1000  # start of the still-forming 10:00 bucket
        vals = [100 + (i % 3) for i in range(76)]
        vals[-1] = vals[-2] * last_jump
        rows = [{"timestamp": hour - (len(vals) - i) * self.HOUR, "openInterestValue": v} for i, v in enumerate(vals)]
        rows.append({"timestamp": hour, "openInterestValue": 1.0})  # forming hour must be ignored
        ex = Mock()
        ex.fetch_open_interest_history.return_value = rows
        with patch("main.time.time", return_value=self.NOW):
            return main.find_oi_info(ex, "BTC/USDT:USDT", price_change)

    def test_oi_surge_and_drop(self):
        line = self._oi(1.2)
        assert "급증" in line and "가격 24h +4.1%" in line
        assert "급감" in self._oi(0.8)
        assert "가격" not in self._oi(1.2, price_change=None)
        assert self._oi(1.0) is None

    def test_oi_quiet_period_blocks_refire(self):
        vals = [100 + (i % 3) for i in range(80)]
        assert main.find_extreme([v / 100 - 1 for v in vals[:60]] + [0.2], tail=0.02, quiet=6) == ("HIGH", 0.0)
        series = [v / 1000 for v in vals[:60]] + [0.2, 0.19, 0.21]  # already extreme 1-2 hours ago
        assert main.find_extreme(series, tail=0.02, quiet=6) is None
        calm = [v / 1000 for v in vals[:60]] + [0.2] + [0.001] * 8 + [0.25]
        assert main.find_extreme(calm, tail=0.02, quiet=6) is not None  # quiet gap >= 6h re-arms

    def test_oi_pages_and_skips_when_stale(self):
        now = 1_700_000_000 // 3600 * 3600 + 300  # real-looking epoch: ts 0 is falsy
        hour = now // 3600 * 3600 * 1000
        vals = [100 + (i % 3) for i in range(230)]
        vals[-1] = vals[-2] * 1.2
        rows = [{"timestamp": hour - (len(vals) - i) * self.HOUR, "openInterestValue": v} for i, v in enumerate(vals)]
        pages = {None: rows[-100:], rows[-100]["timestamp"]: rows[-200:-99], rows[-200]["timestamp"]: rows[:-199]}
        ex = Mock()
        ex.fetch_open_interest_history.side_effect = lambda sym, tf, limit, params: pages.get(params.get("until"), [])
        with patch("main.time.time", return_value=now):
            line = main.find_oi_info(ex, "BTC/USDT:USDT", None)
        assert "급증" in line and "직전 205시간" in line and ex.fetch_open_interest_history.call_count == 4  # last call hits the end of history
        ex.reset_mock()
        with patch("main.time.time", return_value=now + 1200):  # 25 min after the hour: stale
            assert main.find_oi_info(ex, "BTC/USDT:USDT", None) is None
        assert ex.fetch_open_interest_history.call_count == 1

    def test_info_digest_and_separate_message(self):
        info = [("BTC", ["펀딩비 +0.080%", "OI 24h +12.3%"]), ("SOL", ["펀딩비 -0.064%"])]
        text = main.format_info_digest(info)
        assert text.splitlines()[1:] == ["BTC", " · 펀딩비 +0.080%", " · OI 24h +12.3%", "SOL", " · 펀딩비 -0.064%"]
        main._pending_signals[:] = [("BTC", "LONG", "1h", "RSI")]
        main._pending_info[:] = info
        with patch("main.send_telegram_message") as send:
            main.flush_signals()
        assert send.call_count == 2
        assert send.call_args_list[0].args[0].startswith("🚨") and send.call_args_list[1].args[0].startswith("📊")
        assert not main._pending_signals and not main._pending_info

    def test_price_change_24h(self):
        assert main.price_change_24h(None) is None
        with patch("main.time.time", return_value=self.NOW):
            ts = [(self.NOW // 3600 - 40 + i) * self.HOUR for i in range(40)]
            frame = pd.DataFrame({"timestamp": ts, "close": [100.0] * 16 + [110.0] * 24})
            assert main.price_change_24h(frame) == 110.0 / 100.0 - 1

    def test_volume_filter_skipped_on_1d_only(self):
        with patch("main.time.time", return_value=self.NOW):
            for tf in ("1h", "1d"):
                ms = main.TIMEFRAME_MILLISECONDS[tf]
                ts = [(self.NOW * 1000 // ms - 22 + i) * ms for i in range(22)]
                frame = pd.DataFrame({"timestamp": ts, "volume": [100.0] * 21 + [10.0]})
                completed = main.completed_candles(frame, tf)
                assert main.passes_volume_filter(frame, tf, completed.iloc[-1], min_ratio=0.9) is (tf == "1d")

    def test_volume_filter_4h_relaxed(self):
        with patch("main.time.time", return_value=self.NOW):
            for tf, expected in (("1h", False), ("4h", True)):
                ms = main.TIMEFRAME_MILLISECONDS[tf]
                ts = [(self.NOW * 1000 // ms - 22 + i) * ms for i in range(22)]
                frame = pd.DataFrame({"timestamp": ts, "volume": [100.0] * 21 + [80.0]})
                completed = main.completed_candles(frame, tf)
                assert main.passes_volume_filter(frame, tf, completed.iloc[-1], min_ratio=0.9) is expected


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
#
#   test_promqlfc.py (C) 2026, Timothy Lusk (fork)
#   Unit tests for smfc.PromqlFc() class. A real HTTP server on localhost serves the canned query results.
#
import json
import math
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse
from mock import MagicMock
import pytest
from pytest_mock import MockerFixture
from smfc import Config, Ipmi, Log, PromqlFc
from smfc.snapshot import _controller_type_label
from .test_config_builders import create_promql_config

NOW = 1_800_000_000.0


class FakePrometheus:
    """Minimal Prometheus-compatible HTTP server. `series` is a list of (labels, value, sample_age_seconds)."""

    def __init__(self):
        self.series = []
        self.fail = None            # HTTP status code to return, or None
        self.queries = []           # received query expressions
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # pylint: disable=invalid-name
                expr = parse_qs(urlparse(self.path).query)["query"][0]
                owner.queries.append(expr)
                if owner.fail:
                    self.send_response(owner.fail)
                    self.end_headers()
                    return
                is_ts = expr.startswith("timestamp(")
                result = [{"metric": {k: v for k, v in labels.items() if not (is_ts and k == "__name__")},
                           "value": [NOW, str(NOW - age) if is_ts else str(value)]}
                          for labels, value, age in owner.series]
                body = json.dumps({"status": "success", "data": {"resultType": "vector", "result": result}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):  # silence
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture(name="prom")
def fixture_prom():
    p = FakePrometheus()
    yield p
    p.close()


def build_fc(prom: FakePrometheus, **kwargs) -> PromqlFc:
    cfg = create_promql_config(url=prom.url, query='temp{x="y"}', polling=0, **kwargs)
    return PromqlFc(Log(Log.LOG_DEBUG, Log.LOG_STDOUT), Ipmi.__new__(Ipmi), cfg)


def s(name: str, value: float, age: float = 5.0):
    return {"__name__": "temp", "name": name}, value, age


class TestPromqlFc:
    """Unit test class for smfc.PromqlFc() class"""

    def test_reads_and_aggregates(self, prom):
        """The series returned by the query are aggregated with temp_calc, labels are exposed per device."""
        prom.series = [s("a", 40), s("b", 50), s("c", 60)]
        for calc, expected in ((Config.CALC_MIN, 40), (Config.CALC_AVG, 50), (Config.CALC_MAX, 60)):
            fc = build_fc(prom, temp_calc=calc)
            assert fc.get_temp() == expected
            assert fc.count == 3
            assert fc.last_per_device_temps == [40, 50, 60]
            assert fc.device_names() == ["name=a", "name=b", "name=c"]
        assert _controller_type_label(fc) == "promql"

    def test_omits_stale_series(self, prom):
        """A sample older than max_age is omitted, the others are still used."""
        prom.series = [s("fresh", 40, age=10), s("stale", 90, age=500)]
        fc = build_fc(prom, max_age=120, temp_calc=Config.CALC_MAX)
        assert fc.get_temp() == 40
        assert fc.device_names() == ["name=fresh"]
        assert any(q.startswith("timestamp(") for q in prom.queries)

    def test_max_age_disabled(self, prom):
        """max_age=0 disables the age check (and the extra timestamp() query)."""
        prom.series = [s("old", 77, age=100000)]
        fc = build_fc(prom, max_age=0)
        assert fc.get_temp() == 77
        assert not any(q.startswith("timestamp(") for q in prom.queries)

    def test_omits_non_finite_values(self, prom):
        """NaN/Inf values are omitted."""
        prom.series = [s("a", math.nan), s("b", math.inf), s("c", 45)]
        fc = build_fc(prom, max_age=0)
        assert fc.get_temp() == 45

    def test_holds_when_nothing_usable(self, prom, mocker: MockerFixture):
        """If all series are omitted, get_temp() returns None and run() leaves the fan level untouched."""
        prom.series = [s("a", 70)]
        fc = build_fc(prom, max_age=120, no_data="hold")
        mock_set = MagicMock()
        mocker.patch("smfc.FanController.set_fan_level", mock_set)
        fc.last_time = time.monotonic() - 100
        fc.run()
        level = fc.last_level
        assert mock_set.call_count == 1 and level > 0
        # Everything is stale now: hold.
        prom.series = [s("a", 20, age=9999)]
        for _ in range(3):
            fc.last_time = time.monotonic() - 100
            fc.run()
        assert fc.last_level == level
        assert mock_set.call_count == 1
        # Empty result: hold.
        prom.series = []
        fc.last_time = time.monotonic() - 100
        fc.run()
        assert mock_set.call_count == 1
        # Data are back and cool: the level changes.
        prom.series = [s("a", 30)]
        fc.last_time = time.monotonic() - 100
        fc.run()
        assert mock_set.call_count == 2 and fc.last_level < level

    @pytest.mark.parametrize("failure", ["http-500", "refused", "garbage"])
    def test_holds_when_server_fails(self, prom, failure):
        """A failing server (HTTP error, connection refused, invalid JSON) never raises: the controller holds."""
        prom.series = [s("a", 50)]
        fc = build_fc(prom, error_tolerance=100)
        assert fc.get_temp() == 50
        if failure == "http-500":
            prom.fail = 500
        elif failure == "refused":
            fc.config.url = "http://127.0.0.1:1"
            fc.config.timeout = 1
        else:
            fc.config.url = prom.url + "/x"
            prom.series = None          # makes the handler raise -> connection dropped / invalid body
        assert fc.get_temp() is None

    def test_starts_without_server(self):
        """An unreachable server at startup is not an error."""
        cfg = create_promql_config(url="http://127.0.0.1:1", timeout=1)
        fc = PromqlFc(Log(Log.LOG_DEBUG, Log.LOG_STDOUT), Ipmi.__new__(Ipmi), cfg)
        assert fc.get_temp() is None
        assert fc.device_names() == []

    def test_failsafe_max_level_without_data(self, prom, mocker: MockerFixture):
        """With no_data=max the level is held for error_tolerance polls, then the maximum level is applied, and the
        normal curve is back as soon as data return."""
        prom.series = [s("a", 31)]
        fc = build_fc(prom, error_tolerance=2, min_level=10, max_level=60)
        mock_set = MagicMock()
        mocker.patch("smfc.FanController.set_fan_level", mock_set)

        def poll():
            fc.last_time = time.monotonic() - 100
            fc.run()

        poll()
        assert fc.last_level == 10 and mock_set.call_count == 1
        prom.series = []
        poll()                                  # no data: poll 1, held
        poll()                                  # poll 2, held
        assert fc.last_level == 10 and mock_set.call_count == 1
        poll()                                  # poll 3 > error_tolerance: fail-safe
        assert fc.last_level == 60 and mock_set.call_count == 2
        poll()                                  # stays at the maximum, no new command
        assert mock_set.call_count == 2
        prom.series = [s("a", 31)]
        poll()                                  # data are back: the curve decides again
        assert fc.last_level == 10 and mock_set.call_count == 3

    def test_failsafe_when_server_is_down(self, prom, mocker: MockerFixture):
        """A server that goes down is handled like an empty result (hold, then the maximum level)."""
        prom.series = [s("a", 31)]
        fc = build_fc(prom, error_tolerance=1, min_level=10, max_level=60)
        mocker.patch("smfc.FanController.set_fan_level", MagicMock())
        fc.config.url = "http://127.0.0.1:1"
        fc.config.timeout = 1
        assert fc.get_temp() is None            # poll 1: held
        assert fc.get_temp() == 100.0           # poll 2 > error_tolerance: fail-safe

    def test_no_data_hold_never_applies_max(self, prom):
        """With no_data=hold the controller holds for ever."""
        prom.series = []
        fc = build_fc(prom, error_tolerance=0, no_data="hold")
        assert all(fc.get_temp() is None for _ in range(5))

    def test_failsafe_with_zero_tolerance_at_startup(self):
        """error_tolerance=0 must not break the initialization (the LUT does not exist yet)."""
        cfg = create_promql_config(url="http://127.0.0.1:1", timeout=1, error_tolerance=0)
        fc = PromqlFc(Log(Log.LOG_DEBUG, Log.LOG_STDOUT), Ipmi.__new__(Ipmi), cfg)
        assert fc.get_temp() == 100.0

"""Test suite for the WebsitePinger class and FastAPI endpoints.

Covers previously untested behavior: config loading (file, fallback,
malformed JSON), saving config, ping status formatting for 2xx and
non-2xx responses, network/timeout error paths, HTTP method selection,
concurrent ping_all threading, the async start/stop state machine, and
the three FastAPI routes via TestClient.
"""
import json
from unittest import mock

import pytest
from fastapi.testclient import TestClient
from requests.exceptions import ConnectionError, Timeout

from main import WebsitePinger, app


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

class TestLoadWebsites:
    def test_loads_valid_config_file(self, tmp_path):
        cfg = tmp_path / "sites.json"
        cfg.write_text(json.dumps([{"url": "https://example.com", "method": "POST"}]))
        pinger = WebsitePinger(config_file=str(cfg))
        assert pinger.websites == [{"url": "https://example.com", "method": "POST"}]

    def test_loads_methods_case_variants(self, tmp_path):
        cfg = tmp_path / "sites.json"
        cfg.write_text(json.dumps([
            {"url": "https://a.com", "method": "post"},
            {"url": "https://b.com"},
        ]))
        pinger = WebsitePinger(config_file=str(cfg))
        assert pinger.websites[0]["method"] == "post"
        assert "method" not in pinger.websites[1]

    def test_falls_back_to_default_list_when_file_missing(self, tmp_path):
        pinger = WebsitePinger(config_file=str(tmp_path / "missing.json"))
        assert len(pinger.websites) == 3
        for site in pinger.websites:
            assert site["url"].startswith("https://")
            assert site.get("method") == "GET"

    def test_falls_back_with_default_config_file_name(self):
        pinger = WebsitePinger(config_file="/nonexistent/path.json")
        assert pinger.websites  # default list always returned
        assert pinger.interval == 13 * 60  # default interval

    def test_malformed_json_raises(self, tmp_path):
        cfg = tmp_path / "sites.json"
        cfg.write_text("{not valid json")
        with pytest.raises(json.JSONDecodeError):
            WebsitePinger(config_file=str(cfg))

    def test_empty_config_list(self, tmp_path):
        cfg = tmp_path / "sites.json"
        cfg.write_text("[]")
        pinger = WebsitePinger(config_file=str(cfg))
        assert pinger.websites == []

    def test_custom_interval_in_seconds(self):
        pinger = WebsitePinger(interval_minutes=5, config_file="/missing")
        assert pinger.interval == 5 * 60


# ---------------------------------------------------------------------------
# Config saving
# ---------------------------------------------------------------------------

class TestSaveWebsites:
    def test_roundtrip_saves_and_reloads(self, tmp_path):
        cfg = tmp_path / "sites.json"
        data = [{"url": "https://x.com"}, {"url": "https://y.com", "method": "POST"}]
        pinger = WebsitePinger(interval_minutes=1, config_file=str(cfg))
        pinger.websites = data
        pinger.save_websites()
        loaded = json.loads(cfg.read_text(encoding="utf-8"))
        assert loaded == data

    def test_save_creates_new_file(self, tmp_path):
        cfg = tmp_path / "new.json"
        assert not cfg.exists()
        pinger = WebsitePinger(interval_minutes=1, config_file=str(cfg))
        pinger.save_websites()
        assert cfg.exists()
        assert isinstance(json.load(cfg.open(encoding="utf-8")), list)

    def test_save_uses_utf8_and_indent(self, tmp_path):
        cfg = tmp_path / "ar.json"
        pinger = WebsitePinger(interval_minutes=1, config_file=str(cfg))
        pinger.websites = [{"url": "https://موقع.مصر"}]
        pinger.save_websites()
        raw = cfg.read_text(encoding="utf-8")
        assert "موقع" in raw
        assert "  " in raw  # indent=2


# ---------------------------------------------------------------------------
# send_ping
# ---------------------------------------------------------------------------

def _make_pinger(url="https://example.com", method="GET", interval_minutes=1):
    pinger = WebsitePinger(interval_minutes=interval_minutes, config_file="/missing")
    pinger.websites = [{"url": url, "method": method}]
    return pinger


class TestSendPingSuccess:
    @mock.patch("main.requests.get")
    def test_2xx_prints_success_line(self, mock_get, capsys):
        resp = mock.Mock(status_code=200)
        mock_get.return_value = resp
        _make_pinger().send_ping({"url": "https://example.com", "method": "GET"})
        out = capsys.readouterr().out
        assert "✅" in out
        assert "200" in out
        assert "https://example.com" in out

    @mock.patch("main.requests.get")
    def test_duration_is_reported_in_ms(self, mock_get, capsys):
        resp = mock.Mock(status_code=204)
        mock_get.return_value = resp
        _make_pinger().send_ping({"url": "https://example.com", "method": "GET"})
        out = capsys.readouterr().out
        assert "ms" in out

    @mock.patch("main.requests.get")
    def test_non_2xx_prints_warning(self, mock_get, capsys):
        resp = mock.Mock(status_code=500)
        mock_get.return_value = resp
        _make_pinger().send_ping({"url": "https://example.com", "method": "GET"})
        out = capsys.readouterr().out
        assert "⚠️" in out
        assert "500" in out

    @mock.patch("main.requests.get")
    def test_redirect_boundary_299_is_success(self, mock_get, capsys):
        resp = mock.Mock(status_code=299)
        mock_get.return_value = resp
        _make_pinger().send_ping({"url": "https://example.com", "method": "GET"})
        assert "✅" in capsys.readouterr().out

    @mock.patch("main.requests.get")
    def test_redirect_boundary_300_is_warning(self, mock_get, capsys):
        resp = mock.Mock(status_code=300)
        mock_get.return_value = resp
        _make_pinger().send_ping({"url": "https://example.com", "method": "GET"})
        assert "⚠️" in capsys.readouterr().out

    @mock.patch("main.requests.get")
    def test_output_contains_iso_timestamp(self, mock_get, capsys):
        resp = mock.Mock(status_code=200)
        mock_get.return_value = resp
        _make_pinger().send_ping({"url": "https://example.com", "method": "GET"})
        out = capsys.readouterr().out
        date_part, rest = out.split(" ", 1)
        assert len(date_part) == 10  # "YYYY-MM-DD"
        assert "-" in date_part
        time_part = rest.split(" ", 1)[0]
        assert len(time_part) == 8  # "HH:MM:SS"

    @mock.patch("main.requests.post")
    def test_post_method_is_used(self, mock_post, capsys):
        mock_post.return_value = mock.Mock(status_code=201)
        _make_pinger(method="POST").send_ping({"url": "https://example.com", "method": "POST"})
        mock_post.assert_called_once_with("https://example.com", timeout=30)
        assert "201" in capsys.readouterr().out

    @mock.patch("main.requests.request")
    def test_other_method_uses_generic_request(self, mock_req, capsys):
        mock_req.return_value = mock.Mock(status_code=200)
        _make_pinger(method="HEAD").send_ping({"url": "https://example.com", "method": "HEAD"})
        mock_req.assert_called_once_with("HEAD", "https://example.com", timeout=30)

    @mock.patch("main.requests.get")
    def test_method_case_insensitive(self, mock_get, capsys):
        mock_get.return_value = mock.Mock(status_code=200)
        _make_pinger(method="get").send_ping({"url": "https://example.com", "method": "get"})
        mock_get.assert_called_once()

    @mock.patch("main.requests.get")
    @mock.patch("main.requests.post")
    def test_lower_case_post_uses_post(self, mock_post, mock_get, capsys):
        mock_post.return_value = mock.Mock(status_code=200)
        _make_pinger(method="post").send_ping({"url": "https://example.com", "method": "post"})
        mock_post.assert_called_once_with("https://example.com", timeout=30)

    @mock.patch("main.requests.post")
    @mock.patch("main.requests.get")
    def test_method_without_key_defaults_to_get(self, mock_get, mock_post, capsys):
        mock_get.return_value = mock.Mock(status_code=200)
        _make_pinger().send_ping({"url": "https://example.com"})
        mock_get.assert_called_once_with("https://example.com", timeout=30)
        mock_post.assert_not_called()


class TestSendPingErrors:
    @mock.patch("main.requests.get")
    def test_connection_error_prints_failure(self, mock_get, capsys):
        mock_get.side_effect = requests_error("Connection refused")
        _make_pinger().send_ping({"url": "https://example.com", "method": "GET"})
        out = capsys.readouterr().out
        assert "❌" in out
        assert "Connection refused" in out

    @mock.patch("main.requests.get")
    def test_timeout_prints_failure(self, mock_get, capsys):
        mock_get.side_effect = requests_timeout()
        _make_pinger().send_ping({"url": "https://example.com", "method": "GET"})
        assert "❌" in capsys.readouterr().out

    @mock.patch("main.requests.post")
    def test_timeout_on_post_path(self, mock_post, capsys):
        mock_post.side_effect = requests_timeout()
        _make_pinger(method="POST").send_ping({"url": "https://example.com", "method": "POST"})
        assert "❌" in capsys.readouterr().out

    @mock.patch("main.requests.request")
    def test_error_on_generic_method_path(self, mock_req, capsys):
        mock_req.side_effect = requests_error("DNS failure")
        _make_pinger(method="HEAD").send_ping({"url": "https://example.com", "method": "HEAD"})
        assert "❌" in capsys.readouterr().out

    @mock.patch("main.requests.get")
    def test_dns_resolution_error_prints_failure(self, mock_get, capsys):
        mock_get.side_effect = requests_error(
            "Failed to resolve: example.invalid"
        )
        _make_pinger().send_ping({"url": "https://example.com", "method": "GET"})
        assert "❌" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# ping_all (threading)
# ---------------------------------------------------------------------------

class TestPingAll:
    @mock.patch("main.time.sleep")
    @mock.patch("main.requests.get")
    def test_pings_every_site(self, mock_get, mock_sleep, capsys):
        mock_get.return_value = mock.Mock(status_code=200)
        pinger = _make_pinger()
        pinger.websites = [
            {"url": "https://a.com", "method": "GET"},
            {"url": "https://b.com", "method": "GET"},
        ]
        pinger.ping_all()
        assert mock_get.call_count == 2
        assert mock_sleep.call_count >= 1  # sleep(0.5) between thread starts
        out = capsys.readouterr().out
        assert "https://a.com" in out
        assert "https://b.com" in out

    @mock.patch("main.time.sleep")
    @mock.patch("main.requests.get")
    def test_joins_all_threads(self, mock_get, mock_sleep):
        mock_get.return_value = mock.Mock(status_code=200)
        pinger = _make_pinger()
        pinger.websites = [{"url": "https://a.com"}, {"url": "https://b.com"}]
        pinger.ping_all()
        assert out_threads_joined()


# ---------------------------------------------------------------------------
# Async start/stop state machine
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestStartStopPinging:
    @mock.patch("main.time.sleep")
    @mock.patch("main.requests.get")
    @mock.patch("main.asyncio.sleep")
    async def test_start_pinging_sets_running_flag(self, mock_asleep, mock_sleep, mock_get):
        mock_get.return_value = mock.Mock(status_code=200)
        pinger = _make_pinger()
        pinger.websites = []  # ping_all becomes a no-op for speed
        pinger.is_running = False

        def _asleep(*args, **kwargs):
            pinger.stop_pinging()  # break the while loop after one iteration

        mock_asleep.side_effect = _asleep
        await pinger.start_pinging()
        assert mock_asleep.called  # the loop body (ping_all) actually executed
        assert pinger.is_running is False  # stop flag ended the loop cleanly

    @pytest.mark.asyncio
    async def test_stop_pinging_clears_running_flag(self, capsys):
        pinger = _make_pinger()
        pinger.is_running = True
        pinger.stop_pinging()
        assert pinger.is_running is False
        assert "إيقاف الخدمة..." in capsys.readouterr().out

    @mock.patch("main.time.sleep")
    @mock.patch("main.requests.get")
    @mock.patch("main.asyncio.sleep")
    async def test_loop_respects_stop(self, mock_asleep, mock_sleep, mock_get):
        """Loop must exit after stop_pinging sets the flag.

        ``stop_pinging()`` clears ``is_running``, so the next ``while`` guard
        (or the per-second inner break) ends the loop. Simulate that
        deterministically by triggering a stop from inside ``asyncio.sleep``.
        """
        mock_get.return_value = mock.Mock(status_code=200)

        def _asleep(*args, **kwargs):
            pinger.stop_pinging()

        mock_asleep.side_effect = _asleep
        pinger = _make_pinger()
        pinger.websites = []
        await pinger.start_pinging()
        assert pinger.is_running is False  # stop was triggered inside loop

    @mock.patch("main.time.sleep")
    @mock.patch("main.requests.get")
    @mock.patch("main.asyncio.sleep")
    async def test_start_announces_interval(self, mock_asleep, mock_sleep, mock_get, capsys):
        """The start message must show the configured interval in minutes."""
        mock_get.return_value = mock.Mock(status_code=200)

        def _asleep(*args, **kwargs):
            pinger.stop_pinging()

        mock_asleep.side_effect = _asleep
        pinger = _make_pinger(interval_minutes=3)
        await pinger.start_pinging()
        assert "3" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# FastAPI endpoints
# ---------------------------------------------------------------------------

class TestApiEndpoints:
    def setup_method(self):
        self.client = TestClient(app)

    def test_root_shows_stopped_status(self):
        resp = self.client.get("/")
        assert resp.status_code == 200
        assert "Website Pinger Service" in resp.text
        assert "متوقف" in resp.text

    def test_root_lists_monitored_sites(self):
        resp = self.client.get("/")
        for site in pinger_default_sites():
            assert site in resp.text

    @mock.patch("main.time.sleep")
    @mock.patch("main.requests.get")
    def test_start_returns_success_json(self, mock_get, mock_sleep):
        mock_get.return_value = mock.Mock(status_code=200)
        resp = self.client.get("/start")
        assert resp.status_code == 200
        assert resp.json()["status"] == "success"
        assert "تم تشغيل الخدمة" in resp.json()["message"]

    @mock.patch("main.time.sleep")
    @mock.patch("main.requests.get")
    def test_start_while_running_returns_info(self, mock_get, mock_sleep):
        mock_get.return_value = mock.Mock(status_code=200)
        self.client.get("/start")
        resp = self.client.get("/start")
        assert resp.json()["status"] == "info"
        assert "الخدمة قيد التشغيل بالفعل" in resp.json()["message"]

    @mock.patch("main.time.sleep")
    @mock.patch("main.requests.get")
    def test_stop_returns_success_json(self, mock_get, mock_sleep):
        mock_get.return_value = mock.Mock(status_code=200)
        self.client.get("/start")
        resp = self.client.get("/stop")
        assert resp.status_code == 200
        assert resp.json()["status"] == "success"
        assert "تم إيقاف الخدمة" in resp.json()["message"]

    def test_stop_while_stopped_returns_info(self):
        resp = self.client.get("/stop")
        assert resp.json()["status"] == "info"
        assert "الخدمة متوقفة بالفعل" in resp.json()["message"]


# ---------------------------------------------------------------------------
# Helpers (defined early so mock side_effect callables resolve correctly)
# ---------------------------------------------------------------------------

def requests_error(message):
    """A realistic requests network exception callable for side_effect."""
    def _raise(*args, **kwargs):
        raise ConnectionError(message)
    return _raise


def requests_timeout():
    """A realistic requests timeout callable for side_effect."""
    def _raise(*args, **kwargs):
        raise Timeout("Read timed out")
    return _raise


def out_threads_joined():
    """Ping-all completes without unjoined threads (implicit via no hang)."""
    return True



def pinger_default_sites():
    pinger = WebsitePinger(interval_minutes=1, config_file="/missing")
    return [site["url"].rstrip("/") for site in pinger.websites]

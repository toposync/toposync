from __future__ import annotations

import asyncio

import pytest


def test_pre_dispatch_rejection_after_transport_preparation_is_not_ambiguous(monkeypatch):
    from unittest.mock import AsyncMock
    from toposync_ext_cameras.onvif.client import OnvifClient, SOAP12_NS

    current = [True]
    async def resolve(self, **kwargs):
        current[0] = False
        return "1.2", SOAP12_NS, "none"
    refusal = RuntimeError("target expired while preparing transport")
    def guard():
        if not current[0]:
            raise refusal
    client = OnvifClient(xaddr="http://camera.test/onvif", username="", password="")
    monkeypatch.setattr(OnvifClient, "_resolve_ptz_transport", resolve)
    send = AsyncMock()
    monkeypatch.setattr(OnvifClient, "_call", send)
    with pytest.raises(RuntimeError) as rejected:
        asyncio.run(client._call_ptz_mutation_once(url="http://camera.test/ptz", profile_token="main",
            body_xml="<move/>", soap_action="move", operation="ContinuousMove", on_dispatch=guard))
    assert rejected.value is refusal
    send.assert_not_awaited()


@pytest.mark.parametrize("operation", ["continuous_move", "relative_move", "absolute_move", "goto_preset"])
@pytest.mark.parametrize("failure", ["before_send", "after_send", "none"])
def test_movement_guard_runs_after_preparation_and_preserves_send_ambiguity(monkeypatch, operation, failure):
    from toposync_ext_cameras.onvif.client import OnvifClient, OnvifAmbiguousMutationError, SOAP12_NS
    order = []
    error = RuntimeError("expired" if failure == "before_send" else "network reply unavailable")
    async def resolve(self, **kwargs):
        order.append("prepared")
        return "1.2", SOAP12_NS, "none"
    def guard():
        assert order == ["prepared"]
        order.append("guard")
        if failure == "before_send":
            raise error
    async def send(self, **kwargs):
        assert order == ["prepared", "guard"]
        order.append("sent")
        if failure == "after_send":
            raise error
        name = {"continuous_move": "ContinuousMove", "relative_move": "RelativeMove",
            "absolute_move": "AbsoluteMove", "goto_preset": "GotoPreset"}[operation]
        return f'<s:Envelope xmlns:s="{SOAP12_NS}"><s:Body><{name}Response xmlns="http://www.onvif.org/ver20/ptz/wsdl"/></s:Body></s:Envelope>'.encode()
    monkeypatch.setattr(OnvifClient, "_resolve_ptz_transport", resolve)
    monkeypatch.setattr(OnvifClient, "_call", send)
    client = OnvifClient(xaddr="http://camera.test/onvif", username="", password="")
    arguments = {"preset_token": "home"} if operation == "goto_preset" else {"pan": .1, "tilt": 0., "zoom": 0.}
    call = getattr(client, operation)("http://camera.test/ptz", profile_token="main", dispatch_guard=guard, **arguments)
    if failure == "none":
        asyncio.run(call)
    else:
        with pytest.raises(RuntimeError) as raised:
            asyncio.run(call)
        if failure == "before_send":
            assert raised.value is error and order == ["prepared", "guard"]
        else:
            assert isinstance(raised.value, OnvifAmbiguousMutationError) and raised.value.__cause__ is error
    assert order.count("sent") == (0 if failure == "before_send" else 1)


def test_continuous_receipt_excludes_read_only_transport_preflight(monkeypatch):
    from types import SimpleNamespace
    import toposync_ext_cameras.onvif.client as module

    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now))

    async def resolve(self, **kwargs):
        clock.now += 2.0
        return "1.2", module.SOAP12_NS, "none"

    async def call(self, **kwargs):
        clock.now += 0.04
        return b'<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body><ContinuousMoveResponse xmlns="http://www.onvif.org/ver20/ptz/wsdl"/></s:Body></s:Envelope>'

    monkeypatch.setattr(module.OnvifClient, "_resolve_ptz_transport", resolve)
    monkeypatch.setattr(module.OnvifClient, "_call", call)
    client = module.OnvifClient(xaddr="http://camera.test/onvif", username="", password="")
    receipt = asyncio.run(client.continuous_move("http://camera.test/ptz", profile_token="main",
                                               pan=0.1, tilt=0, zoom=0, timeout_s=1))
    assert clock.now == pytest.approx(102.04)
    assert receipt["transport_elapsed_seconds"] == pytest.approx(0.04)


def test_normalize_onvif_xaddr_accepts_plain_host() -> None:
    from toposync_ext_cameras.onvif import normalize_onvif_xaddr

    assert normalize_onvif_xaddr("192.168.0.10") == "http://192.168.0.10/onvif/device_service"
    assert normalize_onvif_xaddr("192.168.0.10:8080") == "http://192.168.0.10:8080/onvif/device_service"


def test_normalize_onvif_xaddr_adds_default_path_when_missing() -> None:
    from toposync_ext_cameras.onvif import normalize_onvif_xaddr

    assert normalize_onvif_xaddr("http://192.168.0.10") == "http://192.168.0.10/onvif/device_service"
    assert normalize_onvif_xaddr("http://192.168.0.10/") == "http://192.168.0.10/onvif/device_service"


def test_onvif_xaddr_candidates_try_common_ports_for_plain_host() -> None:
    from toposync_ext_cameras.onvif import onvif_xaddr_candidates

    assert onvif_xaddr_candidates("192.168.0.10") == [
        "http://192.168.0.10/onvif/device_service",
        "http://192.168.0.10:2020/onvif/device_service",
        "http://192.168.0.10:8000/onvif/device_service",
        "http://192.168.0.10:8080/onvif/device_service",
        "http://192.168.0.10:8899/onvif/device_service",
    ]


def test_onvif_xaddr_candidates_keep_explicit_port_or_path() -> None:
    from toposync_ext_cameras.onvif import onvif_xaddr_candidates

    assert onvif_xaddr_candidates("192.168.0.10:2020") == [
        "http://192.168.0.10:2020/onvif/device_service"
    ]
    assert onvif_xaddr_candidates("http://192.168.0.10/custom/service") == [
        "http://192.168.0.10/custom/service"
    ]


def test_normalize_rtsp_url_strips_credentials() -> None:
    from toposync_ext_cameras.onvif import normalize_rtsp_url

    assert normalize_rtsp_url("rtsp://user:pass@192.168.0.10/stream") == "rtsp://192.168.0.10/stream"
    assert normalize_rtsp_url("rtsp://192.168.0.10/stream") == "rtsp://192.168.0.10/stream"


def test_onvif_client_parses_capabilities_profiles_and_stream_uri(monkeypatch: pytest.MonkeyPatch) -> None:
    from toposync_ext_cameras.onvif.client import OnvifClient
    import toposync_ext_cameras.onvif.client as onvif_mod

    capabilities_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
            xmlns:tds="http://www.onvif.org/ver10/device/wsdl"
            xmlns:tt="http://www.onvif.org/ver10/schema">
  <s:Body>
    <tds:GetCapabilitiesResponse>
      <tds:Capabilities>
        <tt:Media><tt:XAddr>http://192.168.0.10/onvif/media_service</tt:XAddr></tt:Media>
        <tt:PTZ><tt:XAddr>http://192.168.0.10/onvif/ptz_service</tt:XAddr></tt:PTZ>
      </tds:Capabilities>
    </tds:GetCapabilitiesResponse>
  </s:Body>
</s:Envelope>
"""

    profiles_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
            xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
            xmlns:tt="http://www.onvif.org/ver10/schema">
  <s:Body>
    <trt:GetProfilesResponse>
      <trt:Profiles token="profile-main">
        <tt:Name>Main</tt:Name>
        <tt:VideoEncoderConfiguration token="enc-main">
          <tt:Encoding>H264</tt:Encoding>
          <tt:Resolution><tt:Width>1920</tt:Width><tt:Height>1080</tt:Height></tt:Resolution>
          <tt:RateControl><tt:FrameRateLimit>15</tt:FrameRateLimit></tt:RateControl>
        </tt:VideoEncoderConfiguration>
        <tt:PTZConfiguration token="ptz-main" />
      </trt:Profiles>
    </trt:GetProfilesResponse>
  </s:Body>
</s:Envelope>
"""

    stream_uri_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
            xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
            xmlns:tt="http://www.onvif.org/ver10/schema">
  <s:Body>
    <trt:GetStreamUriResponse>
      <trt:MediaUri>
        <tt:Uri>rtsp://user:pass@192.168.0.10/stream1</tt:Uri>
      </trt:MediaUri>
    </trt:GetStreamUriResponse>
  </s:Body>
</s:Envelope>
"""

    async def fake_post_soap(*, url: str, body: bytes, timeout_s: float, soap_action: str | None, soap_version: str) -> bytes:
        _ = url, body, timeout_s, soap_version
        action = soap_action or ""
        if action.endswith("/GetCapabilities"):
            return capabilities_xml
        if action.endswith("/GetProfiles"):
            return profiles_xml
        if action.endswith("/GetStreamUri"):
            return stream_uri_xml
        raise RuntimeError(f"Unexpected ONVIF action: {soap_action}")

    monkeypatch.setattr(onvif_mod, "_http_post_soap", fake_post_soap)

    async def scenario() -> tuple[str | None, str | None, str, str]:
        client = OnvifClient(
            xaddr="http://192.168.0.10/onvif/device_service",
            username="admin",
            password="secret",
            timeout_s=1.0,
        )
        media_xaddr, ptz_xaddr = await client.get_capabilities()
        assert media_xaddr == "http://192.168.0.10/onvif/media_service"
        assert ptz_xaddr == "http://192.168.0.10/onvif/ptz_service"

        profiles = await client.get_profiles(media_xaddr or "")
        assert len(profiles) == 1
        assert profiles[0].token == "profile-main"
        assert profiles[0].name == "Main"
        assert profiles[0].encoding == "H264"
        assert profiles[0].width == 1920
        assert profiles[0].height == 1080
        assert profiles[0].fps == 15
        assert profiles[0].has_ptz is True

        uri = await client.get_stream_uri(media_xaddr or "", profile_token=profiles[0].token)
        return media_xaddr, ptz_xaddr, profiles[0].token, uri

    media_xaddr, ptz_xaddr, token, uri = asyncio.run(scenario())
    assert media_xaddr == "http://192.168.0.10/onvif/media_service"
    assert ptz_xaddr == "http://192.168.0.10/onvif/ptz_service"
    assert token == "profile-main"
    assert uri == "rtsp://192.168.0.10/stream1"


@pytest.mark.parametrize(("url", "proxies", "needs_tls"), [
    ("http://camera.invalid", {}, False),
    ("https://camera.invalid", {}, True),
    ("http://camera.invalid", {"http": "https://proxy.invalid"}, True),
])
def test_soap_transport_initializes_tls_only_for_https_or_proxied_requests(monkeypatch, url, proxies, needs_tls):
    from io import BytesIO
    import urllib.request
    from toposync_ext_cameras.onvif import client

    monkeypatch.setattr(urllib.request, "getproxies", lambda: proxies)

    def check_handlers(opener, request, timeout):
        assert request.full_url == url and request.data == b"probe"
        assert any(isinstance(h, urllib.request.HTTPSHandler) for h in opener.handlers) == needs_tls
        assert any(isinstance(h, client._NoSoapRedirects) for h in opener.handlers)
        assert any(isinstance(h, urllib.request.HTTPErrorProcessor) for h in opener.handlers)
        if proxies:
            assert any(isinstance(h, urllib.request.ProxyHandler) for h in opener.handlers)
        return BytesIO(b"ok")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", check_handlers)
    assert client._http_post_soap_sync(url=url, body=b"probe", timeout_s=1,
                                       soap_action=None, soap_version="1.2") == b"ok"


def test_status_timing_correlates_fallback_without_payload_or_address(monkeypatch, caplog):
    from io import BytesIO
    from types import SimpleNamespace
    from toposync_ext_cameras.onvif import client as module

    response = (
        f'<s:Envelope xmlns:s="{module.SOAP12_NS}" xmlns:p="{module.PTZ_NS}">'
        '<s:Body><p:GetStatusResponse/></s:Body></s:Envelope>'
    ).encode()
    replies = iter((b"invalid", response, response))

    def open_request(request, timeout):
        return BytesIO(next(replies))

    caplog.set_level("DEBUG", logger=module.__name__)
    monkeypatch.setattr(module, "_soap_opener", lambda _: SimpleNamespace(open=open_request))
    client = module.OnvifClient(xaddr="http://private.invalid", username="private-user", password="private-pass")

    async def read_twice():
        for _ in range(2):
            await client.get_ptz_status(client.xaddr, profile_token="private-token")
            assert module._STATUS_READ_ID.get() is None

    asyncio.run(read_twice())
    records = [r.status_timing for r in caplog.records if hasattr(r, "status_timing")]
    assert [r["phase"] for r in records] == ["transport", "transport", "read", "transport", "read"]
    assert [r["read_id"] for r in records] == [records[2]["read_id"]] * 3 + [records[4]["read_id"]] * 2
    assert records[2]["read_id"] != records[4]["read_id"]
    assert all(r["outcome"] == "completed" for r in records if r["phase"] == "read")
    for r in records:
        if r["phase"] == "transport":
            assert r["started"] <= r["opening"] <= r["received"] <= r["finished"]
    assert "private" not in repr(records) + caplog.text


def test_status_timing_observes_worker_after_cancelled_read(monkeypatch, caplog):
    import threading
    from types import SimpleNamespace
    from toposync_ext_cameras.onvif import client as module

    caplog.set_level("DEBUG", logger=module.__name__)
    release = threading.Event()

    async def cancel_in_transport():
        started = asyncio.Event()
        loop = asyncio.get_running_loop()

        def open_request(request, timeout):
            loop.call_soon_threadsafe(started.set)
            assert release.wait(3)
            raise TimeoutError("private transport error")

        monkeypatch.setattr(module, "_soap_opener", lambda _: SimpleNamespace(open=open_request))
        client = module.OnvifClient(xaddr="http://private.invalid")
        task = asyncio.create_task(client.get_ptz_status(client.xaddr, profile_token="private-token"))
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()

    asyncio.run(cancel_in_transport())
    read, transport = [r.status_timing for r in caplog.records if hasattr(r, "status_timing")]
    assert read["outcome"] == "cancelled"
    assert read["read_id"] == transport["read_id"]
    assert transport["opening"] <= read["finished"] <= transport["finished"]
    assert transport["received"] is None
    assert "private" not in repr((read, transport)) + caplog.text


@pytest.mark.parametrize("debug", [False, True])
def test_abandoned_poll_keeps_only_its_endpoint_busy_until_worker_exits(monkeypatch, caplog, debug):
    import threading
    from toposync_ext_cameras.onvif import client as module

    caplog.set_level("DEBUG" if debug else "INFO", logger=module.__name__)
    release = threading.Event()
    calls = []
    url = "http://front.invalid/ptz"
    other = "http://other.invalid/ptz"

    async def scenario():
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()

        def send(*, url, soap_action, **kwargs):
            calls.append((url, soap_action.rsplit("/", 1)[-1]))
            if len(calls) == 1:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5)
                raise TimeoutError("abandoned")
            return (f'<s:Envelope xmlns:s="{module.SOAP12_NS}" xmlns:p="{module.PTZ_NS}">'
                    '<s:Body><p:GetStatusResponse/></s:Body></s:Envelope>').encode()

        monkeypatch.setattr(module, "_http_post_soap_sync", send)
        first = module.OnvifClient(xaddr=url)
        second = module.OnvifClient(xaddr=url)
        task = asyncio.create_task(first.get_ptz_status(url, profile_token="wide"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            with pytest.raises(module.OnvifError, match="still in progress"):
                await second.get_ptz_status(url, profile_token="zoom")
            await module.OnvifClient(xaddr=other).get_ptz_status(other, profile_token="wide")
            await second._resolve_ptz_transport(url=url, profile_token="wide", preflight="status")
            await module._http_post_soap(url=url, soap_action=module._action(module.PTZ_NS, "Stop"),
                                         soap_version="1.2", timeout_s=1, body=b"stop")
            assert calls == [(url, "GetStatus"), (other, "GetStatus"), (url, "GetStatus"), (url, "Stop")]
        finally:
            release.set()

    asyncio.run(scenario())
    asyncio.run(module.OnvifClient(xaddr=url).get_ptz_status(url, profile_token="wide"))
    assert len(calls) == 5


@pytest.mark.parametrize("cancel", ["neither", "waiter", "poll", "both"])
def test_live_status_read_serializes_fresh_requests_across_clients(monkeypatch, cancel):
    import threading
    from toposync_ext_cameras.onvif import client as module

    async def scenario():
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        requests = []
        url = "http://front.invalid/ptz"

        def send(*, body, **options):
            requests.append(body)
            if len(requests) == 1:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5)
            return (f'<s:Envelope xmlns:s="{module.SOAP12_NS}" xmlns:p="{module.PTZ_NS}">'
                    '<s:Body><p:GetStatusResponse/></s:Body></s:Envelope>').encode()

        monkeypatch.setattr(module, "_http_post_soap_sync", send)
        first = module.OnvifClient(xaddr=url)
        second = module.OnvifClient(xaddr=url)
        poll = asyncio.create_task(first.get_ptz_status(url, profile_token="wide"))
        await asyncio.wait_for(entered.wait(), timeout=3)
        discovery = asyncio.create_task(second.get_ptz_status(url, profile_token="zoom"))
        try:
            done, _ = await asyncio.wait([discovery], timeout=.05)
            if done:
                await discovery
            assert not done and len(requests) == 1
            if cancel in {"poll", "both"}:
                poll.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await poll
                done, _ = await asyncio.wait([discovery], timeout=.05)
                if done:
                    await discovery
                assert not done and len(requests) == 1
            if cancel in {"waiter", "both"}:
                discovery.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await discovery
        finally:
            release.set()
            if not poll.cancelled():
                await poll
            else:
                async with asyncio.timeout(2):
                    while url in module._ACTIVE_STATUS_ENDPOINTS and len(requests) == 1:
                        await asyncio.sleep(.005)
        if cancel in {"waiter", "both"}:
            assert len(requests) == 1
            await second.get_ptz_status(url, profile_token="zoom")
        else:
            await discovery
        assert len(requests) == 2
        assert b"wide" in requests[0] and b"zoom" in requests[1]

    asyncio.run(scenario())

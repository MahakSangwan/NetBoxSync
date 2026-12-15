"""Riding out network drops (D49)."""

from typing import Any

import grpc
import pytest
import requests
from netboxlabs.diode.sdk import client as diode_client
from netboxlabs.diode.sdk.exceptions import DiodeClientError
from netsdk.core import AuthenticationError, DeviceConnectionError, DeviceTimeoutError
from requests.adapters import HTTPAdapter
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from netboxsync import diode, retry
from netboxsync.collect import CollectError, collect_transient
from netboxsync.netbox import NetBoxError, api_from_env


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def failing(errors: list[Exception], result: Any = "ok") -> Any:
    def call() -> Any:
        if errors:
            raise errors.pop(0)
        return result

    return call


def test_transient_errors_are_retried_with_backoff() -> None:
    clock = Clock()
    errors: list[Exception] = [OSError("down")] * 3
    got = retry.retry("x", failing(errors), lambda e: True, sleep=clock.sleep, clock=clock)
    assert got == "ok"
    assert clock.slept == [5, 10, 20]


def test_it_gives_up_after_the_window() -> None:
    clock = Clock()
    with pytest.raises(OSError, match="down"):
        retry.retry(
            "x", failing([OSError("down")] * 100), lambda e: True, sleep=clock.sleep, clock=clock
        )
    # 5, 10, 20, 40, 60, 60, 60, then what's left of the five minutes.
    assert clock.slept == [5, 10, 20, 40, 60, 60, 60, 45]
    assert sum(clock.slept) == retry.RETRY_WINDOW


def test_other_errors_are_not_retried() -> None:
    clock = Clock()
    with pytest.raises(ValueError, match="bad"):
        retry.retry("x", failing([ValueError("bad")]), lambda e: False, sleep=clock.sleep)
    assert clock.slept == []


def refused() -> requests.ConnectionError:
    reason = NewConnectionError(None, "Connection refused")  # type: ignore[arg-type]
    return requests.ConnectionError(MaxRetryError(None, "/", reason))  # type: ignore[arg-type]


def reset() -> requests.ConnectionError:
    return requests.ConnectionError(ProtocolError("Connection reset by peer"))


def test_what_never_reached_the_server() -> None:
    assert retry.never_sent(refused())
    assert retry.never_sent(requests.ConnectTimeout())
    assert not retry.never_sent(reset())
    assert not retry.never_sent(requests.ReadTimeout())


class Response:
    def __init__(self, status: int = 200, body_error: Exception | None = None) -> None:
        self.status_code = status
        self.reason = "Gateway Timeout" if status == 504 else "OK"
        self.body_error = body_error

    @property
    def content(self) -> bytes:
        if self.body_error:
            raise self.body_error
        return b"{}"


def send_with(
    monkeypatch: pytest.MonkeyPatch, errors: list[Any], method: str, final: Any = "response"
) -> Any:
    seen: list[Any] = []

    def fake_send(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs.get("timeout"))
        if errors:
            e = errors.pop(0)
            if isinstance(e, Response):
                return e
            raise e
        return Response() if final == "response" else final

    monkeypatch.setattr(HTTPAdapter, "send", fake_send)
    adapter = retry.RetryingAdapter(
        lambda exc: NetBoxError(f"gave up: {exc}"), sleep=lambda s: None
    )
    request = requests.Request(method, "https://netbox.example.net/api/dcim/devices/?q=1").prepare()
    return adapter.send(request), seen


def test_reads_are_retried_on_any_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    got, seen = send_with(monkeypatch, [requests.ReadTimeout(), reset()], "GET")
    assert got.status_code == 200
    assert seen == [retry.HTTP_TIMEOUT] * 3


def test_a_drop_while_downloading_the_body_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    stalled = Response(body_error=requests.ConnectionError("Read timed out."))
    cut = Response(body_error=requests.exceptions.ChunkedEncodingError("reset"))
    got, seen = send_with(monkeypatch, [stalled, cut], "GET")
    assert got.status_code == 200
    assert len(seen) == 3
    # A write whose answer was lost may have been applied: not repeated.
    with pytest.raises(NetBoxError, match="gave up"):
        send_with(monkeypatch, [Response(body_error=requests.ConnectionError("x"))], "POST")


def test_a_gateway_timeout_on_a_read_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    got, seen = send_with(monkeypatch, [Response(504), Response(502)], "GET")
    assert got.status_code == 200
    assert len(seen) == 3
    # On a write it's passed on as the HTTP error it is.
    got, seen = send_with(monkeypatch, [Response(504)], "POST")
    assert got.status_code == 504
    assert len(seen) == 1


def test_writes_are_retried_only_when_never_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    got, _ = send_with(monkeypatch, [refused()], "POST")
    assert got.status_code == 200
    # A write that may have arrived isn't repeated: the device fails instead.
    with pytest.raises(NetBoxError, match="gave up"):
        send_with(monkeypatch, [requests.ReadTimeout()], "POST")


def test_the_netbox_session_has_the_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NETBOX_URL", "https://netbox.example.net")
    monkeypatch.setenv("NETBOX_TOKEN", "x")
    api = api_from_env("NETBOX_TOKEN")
    assert isinstance(
        api.http_session.get_adapter("https://netbox.example.net/"), retry.RetryingAdapter
    )


class RpcError(grpc.RpcError):  # type: ignore[misc]
    def __init__(self, code: grpc.StatusCode) -> None:
        self._code = code

    def code(self) -> grpc.StatusCode:
        return self._code

    def details(self) -> str:
        return "socket closed"


def test_diode_ingest_is_resent_when_the_network_drops(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("netboxsync.retry.time.sleep", lambda s: None)
    ingester = diode.DiodeIngester.__new__(diode.DiodeIngester)
    ingester.target = "grpc://diode"
    errors: list[Exception] = [DiodeClientError(RpcError(grpc.StatusCode.UNAVAILABLE))]

    class Client:
        def ingest(self, **kw: Any) -> str:
            return failing(errors, "accepted")()  # type: ignore[no-any-return]

    ingester._client = Client()  # type: ignore[assignment]
    assert ingester.ingest([]) == "accepted"
    errors.append(DiodeClientError(RpcError(grpc.StatusCode.INVALID_ARGUMENT)))
    with pytest.raises(diode.IngestError, match="INVALID_ARGUMENT"):
        ingester.ingest([])


def test_the_diode_login_gets_timeouts() -> None:
    # Fails if the SDK renames what's wrapped.
    diode._login_with_timeouts()
    configure = diode_client._DiodeAuthentication._configure_auth_session
    assert getattr(configure, "_netboxsync", False)
    session = requests.Session()
    auth = diode_client._DiodeAuthentication.__new__(diode_client._DiodeAuthentication)
    auth._tls_verify = True
    auth._certificates = None
    configure(auth, session)
    assert isinstance(session.get_adapter("https://diode/"), retry.RetryingAdapter)
    diode._login_with_timeouts()  # once only
    assert diode_client._DiodeAuthentication._configure_auth_session is configure


def test_which_collect_failures_are_retried() -> None:
    def failed(cause: Exception) -> CollectError:
        try:
            raise CollectError("x") from cause
        except CollectError as exc:
            return exc

    assert collect_transient(failed(DeviceConnectionError("dropped")))
    assert collect_transient(failed(DeviceTimeoutError("slow")))
    assert not collect_transient(failed(AuthenticationError("denied")))
    assert not collect_transient(CollectError("required getter 'facts' failed"))

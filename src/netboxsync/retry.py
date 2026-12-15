"""Riding out network drops (D49).

A VPN or wifi drop can leave a connection silent: no reset, no data. Every
network call therefore has a timeout, and a call that fails because the
network is gone is retried with backoff (5 s, 10 s, 20 s, ... at most 60 s
apart) for up to five minutes. If it still fails, the error goes up and that
device fails; the run moves on to the next one (D36). Rerunning is safe:
every step is idempotent.

What's retried is decided per call: a read always, a write only when it
never reached the server (it can't have been applied twice).
"""

import logging
import time
from collections.abc import Callable
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

log = logging.getLogger(__name__)

#: Seconds a call keeps being retried before its error goes up (Mahak: 5 min).
RETRY_WINDOW = 300.0
FIRST_DELAY = 5.0
MAX_DELAY = 60.0
#: HTTP (connect, read) timeouts in seconds: a silent connection fails
#: instead of hanging.
HTTP_TIMEOUT = (10.0, 60.0)
#: Methods safe to repeat whether or not the first try reached the server.
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def retry[T](
    what: str,
    call: Callable[[], T],
    transient: Callable[[Exception], bool],
    *,
    window: float = RETRY_WINDOW,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
) -> T:
    """`call()`, retried while it raises a `transient` error, for up to `window`."""
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    deadline = clock() + window
    attempt = 1
    while True:
        try:
            return call()
        except Exception as exc:
            left = deadline - clock()
            if not transient(exc) or left <= 0:
                raise
            delay = min(FIRST_DELAY * 2 ** (attempt - 1), MAX_DELAY, left)
            log.warning(
                "%s failed (%s); network trouble? retrying in %.0fs (attempt %d, "
                "giving up after %.0f min)",
                what,
                _short(exc),
                delay,
                attempt + 1,
                window / 60,
            )
            sleep(delay)
            attempt += 1


def _short(exc: BaseException) -> str:
    text = str(exc).splitlines()[0] if str(exc) else ""
    return f"{type(exc).__name__}: {text[:200]}" if text else type(exc).__name__


def never_sent(exc: BaseException) -> bool:
    """The request never reached the server: connecting failed (refused,
    unreachable, DNS, connect timeout)."""
    if isinstance(exc, requests.ConnectTimeout):
        return True
    if not isinstance(exc, requests.ConnectionError):
        return False
    reason = getattr(exc.args[0], "reason", None) if exc.args else None
    return isinstance(reason, (NewConnectionError, ConnectTimeoutError))


def network_error(exc: BaseException) -> bool:
    return isinstance(exc, (requests.ConnectionError, requests.Timeout))


class RetryingAdapter(HTTPAdapter):
    """Timeouts and retries for every request a `requests` session sends.

    Reads (and, with `repeat_all`, every request) are retried on any network
    error; other writes only when they never reached the server. When it
    gives up, `give_up(exc)` is raised in place of the `requests` error.
    """

    def __init__(
        self,
        give_up: Callable[[Exception], Exception],
        *,
        repeat_all: bool = False,
        window: float = RETRY_WINDOW,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        super().__init__()
        self._give_up = give_up
        self._repeat_all = repeat_all
        self._window = window
        self._sleep = sleep

    def send(self, request: Any, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = HTTP_TIMEOUT
        safe = self._repeat_all or request.method in _SAFE_METHODS

        def transient(exc: Exception) -> bool:
            return network_error(exc) if safe else never_sent(exc)

        path = (request.path_url or "").split("?", 1)[0]
        try:
            return retry(
                f"{request.method} {path}",
                lambda: super(RetryingAdapter, self).send(request, *args, **kwargs),
                transient,
                window=self._window,
                sleep=self._sleep,
            )
        except (requests.ConnectionError, requests.Timeout) as exc:
            raise self._give_up(exc) from exc


def mount(session: requests.Session, adapter: HTTPAdapter) -> None:
    session.mount("https://", adapter)
    session.mount("http://", adapter)

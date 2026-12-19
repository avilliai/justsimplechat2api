from collections import OrderedDict
import httpx


class _BorrowedAsyncTransport(httpx.AsyncBaseTransport):
    """Wraps a shared AsyncHTTPTransport so closing an individual AsyncClient
    never tears down the shared TCP/TLS/DNS connection pool while still giving
    each AsyncClient its own completely isolated cookie jar.
    """

    def __init__(self, inner: httpx.AsyncHTTPTransport):
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        return None


_shared_transport: httpx.AsyncHTTPTransport | None = None
_proxy_transports: OrderedDict[str, httpx.AsyncHTTPTransport] = OrderedDict()
MAX_PROXY_TRANSPORTS = 64


def get_shared_transport() -> _BorrowedAsyncTransport:
    global _shared_transport
    if _shared_transport is None:
        _shared_transport = httpx.AsyncHTTPTransport(
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=120.0),
            retries=1,
        )
    return _BorrowedAsyncTransport(_shared_transport)


def get_proxy_transport(proxy: str) -> _BorrowedAsyncTransport:
    transport = _proxy_transports.get(proxy)
    if transport is not None:
        _proxy_transports.move_to_end(proxy)
        return _BorrowedAsyncTransport(transport)
    transport = httpx.AsyncHTTPTransport(
        proxy=proxy,
        limits=httpx.Limits(max_connections=16, max_keepalive_connections=8, keepalive_expiry=90.0),
        retries=1,
    )
    _proxy_transports[proxy] = transport
    while len(_proxy_transports) > MAX_PROXY_TRANSPORTS:
        _proxy_transports.popitem(last=False)
    return _BorrowedAsyncTransport(transport)


def client_transport_kwargs(proxy: str | None) -> dict:
    if proxy:
        return {"transport": get_proxy_transport(proxy)}
    return {"transport": get_shared_transport()}


async def reset_proxy_transports() -> None:
    transports = list(_proxy_transports.values())
    _proxy_transports.clear()
    for t in transports:
        try:
            await t.aclose()
        except Exception:
            pass


async def close_shared_transport() -> None:
    global _shared_transport
    if _shared_transport is not None:
        transport = _shared_transport
        _shared_transport = None
        await transport.aclose()
    await reset_proxy_transports()

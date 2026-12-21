"""Read a key's own OpenRouter spending limit, never account or workspace credits."""
import http.client
import json
import os
import ssl
import sys
import time
from decimal import Decimal
from typing import NamedTuple

HOST = "openrouter.ai"
PATH = "/api/v1/key"
TIMEOUT = 10
MAX_BYTES = 64 * 1024


class BalanceError(Exception):
    """Stable safe code; no request, credential, or provider text in the message."""


class KeyLimit(NamedTuple):
    limit: Decimal | None
    limit_remaining: Decimal | None


def _fetch(key: str) -> bytes:
    # SSLContext() does not opt into TLS key logging from the environment.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    connection = http.client.HTTPSConnection(HOST, timeout=TIMEOUT, context=context)
    try:
        # http.client never follows redirects and doesn't read proxy settings.
        deadline = time.monotonic() + TIMEOUT
        connection.request("GET", PATH, headers={"Authorization": "Bearer " + key})
        with connection.getresponse() as response:
            status = response.status
            if status != 200:
                if 300 <= status < 400:
                    raise BalanceError("redirect_refused")
                if status in (401, 403):
                    raise BalanceError("access_denied")
                if status == 429:
                    raise BalanceError("rate_limited")
                raise BalanceError("provider_unavailable")
            body = bytearray()
            while len(body) <= MAX_BYTES:
                if time.monotonic() >= deadline:
                    raise BalanceError("timeout")
                piece = response.read1(min(8192, MAX_BYTES + 1 - len(body)))
                if not piece:
                    return bytes(body)
                body.extend(piece)
            raise BalanceError("response_too_large")
    finally:
        connection.close()


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError


def parse_balance(body: bytes) -> KeyLimit:
    if len(body) > MAX_BYTES:
        raise BalanceError("response_too_large")
    try:
        data = json.loads(body.decode("utf-8"), parse_float=Decimal, parse_int=Decimal,
                          parse_constant=_invalid_constant, object_pairs_hook=_unique_fields)["data"]
        result = KeyLimit(data["limit"], data["limit_remaining"])
        if any(n is not None and (not isinstance(n, Decimal) or not n.is_finite() or n < 0)
               for n in result):
            raise ValueError
        if (result.limit is None) != (result.limit_remaining is None):
            raise ValueError
        if result.limit is not None and result.limit_remaining > result.limit:
            raise ValueError
        return result
    except (ValueError, KeyError, TypeError, RecursionError, ArithmeticError):
        pass
    raise BalanceError("invalid_response")


def read_balance(*, environ=None, fetch=None) -> KeyLimit:
    """Host-only read. Injection points are for offline tests, not CLI options."""
    key = (os.environ if environ is None else environ).get("OPENROUTER_API_KEY")
    if not key:
        raise BalanceError("missing_key")
    if not key.isascii() or not all(33 <= ord(c) <= 126 for c in key):
        raise BalanceError("invalid_key")
    try:
        body = (fetch or _fetch)(key)
    except TimeoutError:
        code = "timeout"
    except (OSError, http.client.HTTPException):
        code = "network_error"
    else:
        return parse_balance(body)
    raise BalanceError(code)


def main() -> int:
    if len(sys.argv) != 1:
        print("unexpected_arguments", file=sys.stderr)
        return 2
    try:
        result = read_balance()
    except BalanceError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    # Decimal serialization keeps small amounts exact, with numeric JSON fields.
    values = ["null" if v is None else str(v) for v in result]
    print('{"limit": %s, "limit_remaining": %s}' % tuple(values))
    return 0


if __name__ == "__main__":
    sys.exit(main())

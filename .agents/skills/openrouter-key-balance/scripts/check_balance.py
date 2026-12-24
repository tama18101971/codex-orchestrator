"""Read OpenRouter key limits and account credits without calling inference endpoints."""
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
CREDITS_PATH = "/api/v1/credits"
KEY_ENV = "OPENROUTER_API_KEY"
MANAGEMENT_KEY_ENV = "OPENROUTER_MANAGEMENT_KEY"
TIMEOUT = 10
MAX_BYTES = 64 * 1024


class BalanceError(Exception):
    """Stable safe code; no request, credential, or provider text in the message."""


class KeyLimit(NamedTuple):
    limit: Decimal | None
    limit_remaining: Decimal | None


class KeyBudget(NamedTuple):
    limit: Decimal | None
    limit_remaining: Decimal | None
    effective_budget_remaining: Decimal | None


class AccountCredits(NamedTuple):
    total_credits: Decimal
    total_usage: Decimal
    balance: Decimal


def _validate_key(key: str | None) -> str:
    if not key:
        raise BalanceError("missing_key")
    if not key.isascii() or not all(33 <= ord(c) <= 126 for c in key):
        raise BalanceError("invalid_key")
    return key


def _fetch(key: str, path: str = PATH, timeout: float = TIMEOUT) -> bytes:
    # SSLContext() does not opt into TLS key logging from the environment.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    effective_timeout = max(0.1, float(timeout))
    connection = http.client.HTTPSConnection(HOST, timeout=effective_timeout, context=context)
    try:
        # http.client never follows redirects and doesn't read proxy settings.
        deadline = time.monotonic() + effective_timeout
        connection.request("GET", path, headers={"Authorization": "Bearer " + key})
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


def _load_data(body: bytes) -> dict:
    if len(body) > MAX_BYTES:
        raise BalanceError("response_too_large")
    try:
        data = json.loads(body.decode("utf-8"), parse_float=Decimal, parse_int=Decimal,
                          parse_constant=_invalid_constant, object_pairs_hook=_unique_fields)["data"]
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (ValueError, KeyError, TypeError, RecursionError):
        pass
    raise BalanceError("invalid_response")


def parse_key_budget(body: bytes) -> KeyBudget:
    data = _load_data(body)
    try:
        limit, remaining = data["limit"], data["limit_remaining"]
        if any(n is not None and (not isinstance(n, Decimal) or not n.is_finite() or n < 0)
               for n in (limit, remaining)):
            raise ValueError
        if (limit is None) != (remaining is None):
            raise ValueError
        if limit is not None and remaining > limit:
            raise ValueError
        effective = data.get("effective_budget")
        if effective is None:
            effective_remaining = None
        else:
            if not isinstance(effective, dict):
                raise ValueError
            effective_remaining = effective["remaining_usd"]
            if effective_remaining is not None and (
                not isinstance(effective_remaining, Decimal) or not effective_remaining.is_finite()
            ):
                raise ValueError
        return KeyBudget(limit, remaining, effective_remaining)
    except (ValueError, KeyError, TypeError, ArithmeticError):
        pass
    raise BalanceError("invalid_response")


def parse_balance(body: bytes) -> KeyLimit:
    result = parse_key_budget(body)
    return KeyLimit(result.limit, result.limit_remaining)


def parse_credits(body: bytes) -> AccountCredits:
    data = _load_data(body)
    try:
        total_credits, total_usage = data["total_credits"], data["total_usage"]
        if not isinstance(total_credits, Decimal) or not total_credits.is_finite():
            raise ValueError
        if not isinstance(total_usage, Decimal) or not total_usage.is_finite() or total_usage < 0:
            raise ValueError
        balance = total_credits - total_usage
        if not balance.is_finite():
            raise ValueError
        return AccountCredits(total_credits, total_usage, balance)
    except (ValueError, KeyError, TypeError, ArithmeticError):
        pass
    raise BalanceError("invalid_response")


def select_credits_key(environ=None) -> tuple[str, bool]:
    source = os.environ if environ is None else environ
    mgmt_key = source.get(MANAGEMENT_KEY_ENV)
    if mgmt_key:
        return _validate_key(mgmt_key), True
    return _validate_key(source.get(KEY_ENV)), False


def _read_path(key: str, path: str, timeout: float, fetch) -> bytes:
    try:
        if fetch is not None:
            return fetch(key, path=path, timeout=timeout)
        return _fetch(key, path=path, timeout=timeout)
    except TimeoutError:
        code = "timeout"
    except (OSError, http.client.HTTPException):
        code = "network_error"
    raise BalanceError(code)


def read_balance(*, environ=None, fetch=None) -> KeyLimit:
    """Host-only read. Injection points are for offline tests, not CLI options."""
    key = _validate_key((os.environ if environ is None else environ).get(KEY_ENV))
    try:
        body = (fetch or _fetch)(key)
    except TimeoutError:
        code = "timeout"
    except (OSError, http.client.HTTPException):
        code = "network_error"
    else:
        return parse_balance(body)
    raise BalanceError(code)


def read_key_budget(*, environ=None, fetch=None, timeout: float = TIMEOUT) -> KeyBudget:
    """Host-only read of /api/v1/key using OPENROUTER_API_KEY only."""
    key = _validate_key((os.environ if environ is None else environ).get(KEY_ENV))
    body = _read_path(key, PATH, timeout, fetch)
    return parse_key_budget(body)


def read_credits(*, environ=None, fetch=None, timeout: float = TIMEOUT) -> tuple[AccountCredits, bool]:
    """Host-only read of GET /api/v1/credits. OPENROUTER_MANAGEMENT_KEY is used only here."""
    key, used_management_key = select_credits_key(environ)
    body = _read_path(key, CREDITS_PATH, timeout, fetch)
    return parse_credits(body), used_management_key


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

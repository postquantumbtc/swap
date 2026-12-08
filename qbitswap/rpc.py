import json
import os
import threading
import time
from decimal import Decimal
from email.utils import parsedate_to_datetime
from math import ceil, isfinite
from urllib.parse import quote, urlsplit

import requests

from .catalog import CHAINS, QBIT_GENESIS, network


class Unavailable(Exception):
    """An upstream response is unavailable, inconsistent or incomplete."""


class RateLimited(Unavailable):
    def __init__(self, retry_after):
        super().__init__("Upstream RPC rate limit reached.")
        try:
            seconds = int(retry_after)
        except (TypeError, ValueError):
            try:
                seconds = ceil(parsedate_to_datetime(retry_after).timestamp() - time.time())
            except (TypeError, ValueError, OverflowError):
                seconds = 60
        self.retry_after = max(5, seconds)


class RPCError(Unavailable):
    def __init__(self, method, code):
        super().__init__(f"{method} failed ({code}).")
        self.code = code


class LogRangeError(RPCError):
    """The provider requires a smaller eth_getLogs block range."""


class RequestPacer:
    def __init__(self):
        self.lock = threading.Lock()
        self.next_request = 0
        self.retry_at = 0

    def wait(self, interval):
        with self.lock:
            now = time.monotonic()
            if self.retry_at > now:
                raise RateLimited(ceil(self.retry_at - now))
            if self.next_request > now:
                time.sleep(self.next_request - now)
            self.next_request = time.monotonic() + interval

    def defer(self, seconds):
        with self.lock:
            self.retry_at = max(self.retry_at, time.monotonic() + seconds)


_provider_pacers = {}


class Endpoint:
    def __init__(self, url, headers=None, auth=None, interval=0):
        self.url = url.rstrip("/")
        self.http = requests.Session()
        self.http.headers.update(headers or {})
        self.http.auth = auth
        self.trace_endpoint = None
        if not isfinite(interval) or interval < 0:
            raise ValueError("RPC request intervals must be finite and nonnegative.")
        self.interval = interval
        self.pacer = None
        if interval:
            host = urlsplit(url).hostname
            group = "gateway.tatum.io" if host.endswith(".gateway.tatum.io") else host
            self.pacer = _provider_pacers.setdefault(group, RequestPacer())

    def post(self, path, payload):
        if self.pacer:
            self.pacer.wait(self.interval)
        try:
            reply = self.http.post(self.url + path, json=payload, timeout=(5, 35), allow_redirects=False)
            if reply.status_code == 429:
                limit = RateLimited(reply.headers.get("Retry-After"))
                if self.pacer:
                    self.pacer.defer(limit.retry_after)
                raise limit
            if reply.status_code == 413 and isinstance(payload, dict) and payload.get("method") == "eth_getLogs":
                raise LogRangeError("eth_getLogs", 413)
            if reply.status_code == 403 and isinstance(payload, dict) and "method" in payload:
                body = reply.json()
                error = body.get("error") if isinstance(body, dict) else None
                if isinstance(error, dict) and isinstance(error.get("code"), int):
                    raise RPCError(payload["method"], error["code"])
            if reply.status_code not in (200, 400, 500):
                raise Unavailable(f"Upstream HTTP {reply.status_code}.")
            return reply.json(parse_float=Decimal)
        except (requests.RequestException, ValueError) as exc:
            raise Unavailable("Upstream connection or response failed.") from exc

    def rpc(self, method, *params, path=""):
        reply = self.post(path, {"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)})
        if reply.get("error"):
            error = reply["error"]
            message = str(error.get("message", "")).lower()
            if method == "eth_getLogs" and any(
                term in message for term in ("block range", "ranges over", "too many results", "query returned more than")
            ):
                raise LogRangeError(method, error.get("code"))
            raise RPCError(method, error.get("code"))
        if "result" not in reply:
            raise Unavailable(f"Incomplete {method} response.")
        return reply["result"]

    def batch(self, calls):
        if self.pacer:
            return [self.rpc(method, *params) for method, params in calls]
        output = []
        for start in range(0, len(calls), 50):
            chunk = calls[start : start + 50]
            reply = self.post(
                "",
                [
                    {"jsonrpc": "2.0", "id": i, "method": method, "params": params}
                    for i, (method, params) in enumerate(chunk)
                ],
            )
            if not isinstance(reply, list) or len(reply) != len(chunk):
                raise Unavailable("Incomplete RPC batch.")
            items = {r["id"]: r for r in reply}
            for i, (method, _) in enumerate(chunk):
                if i in items and isinstance(items[i].get("error"), dict):
                    raise RPCError(method, items[i]["error"].get("code"))
                if i not in items or "result" not in items[i] or items[i].get("error"):
                    raise Unavailable(f"Incomplete {method} result.")
                output.append(items[i]["result"])
        return output


def configured_endpoint(prefix, side):
    return Endpoint(
        os.environ[prefix + side],
        json.loads(os.getenv(prefix + "HEADERS_" + side, "{}")),
        interval=float(os.getenv(prefix + "INTERVAL_" + side, "0")),
    )


def providers(key):
    prefix = f"SWAP_{key.upper()}_RPC_"
    urls = [os.environ[prefix + side] for side in ("A", "B")]
    parsed = [urlsplit(url) for url in urls]
    hosts = {(p.hostname or "").rstrip(".") for p in parsed}
    if urls[0].rstrip("/") == urls[1].rstrip("/") or (
        network() in ("main", "aden")
        and (
            len(hosts) != 2
            or (
                any(p.scheme != "https" for p in parsed)
                and not (key == "qbit" and {p.hostname for p in parsed} == {"qbit-node", "qbit-observer"})
            )
        )
    ):
        raise Unavailable("Configure two independent source RPC providers.")
    pair = tuple(configured_endpoint(prefix, side) for side in "AB")
    trace_prefix = f"SWAP_{key.upper()}_TRACE_RPC_"
    primary_hosts_distinct = len(hosts) == 2
    for side, primary in zip("AB", pair):
        trace_url = os.getenv(trace_prefix + side)
        if trace_url:
            trace = urlsplit(trace_url)
            host = (trace.hostname or "").rstrip(".")
            if key not in CHAINS or CHAINS[key].family != "evm":
                raise Unavailable("A trace endpoint requires an EVM network.")
            if not primary_hosts_distinct or trace.scheme != "https" or not host or host in hosts:
                raise Unavailable("Configure an independent HTTPS trace provider.")
            hosts.add(host)
            primary.trace_endpoint = configured_endpoint(trace_prefix, side)
    return pair


class Core(Endpoint):
    def __init__(self):
        super().__init__(
            os.environ["QBIT_RPC_URL"], auth=(os.environ["QBIT_RPC_USER"], os.environ["QBIT_RPC_PASSWORD"])
        )
        self.wallet_path = "/wallet/" + quote(os.environ["QBIT_WALLET"], safe="")
        if self.rpc("getblockhash", 0) != QBIT_GENESIS[network()]:
            raise Unavailable("Qbitcoin genesis does not match the deployment.")

    def wallet(self, method, *params):
        return self.rpc(method, *params, path=self.wallet_path)

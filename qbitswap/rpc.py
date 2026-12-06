import json
import os
import time
from decimal import Decimal
from email.utils import parsedate_to_datetime
from math import ceil
from urllib.parse import quote, urlsplit

import requests

from .catalog import QBIT_GENESIS, network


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


class Endpoint:
    def __init__(self, url, headers=None, auth=None):
        self.url = url.rstrip("/")
        self.http = requests.Session()
        self.http.headers.update(headers or {})
        self.http.auth = auth

    def post(self, path, payload):
        try:
            reply = self.http.post(self.url + path, json=payload, timeout=(5, 35), allow_redirects=False)
            if reply.status_code == 429:
                raise RateLimited(reply.headers.get("Retry-After"))
            if reply.status_code not in (200, 400, 500):
                raise Unavailable(f"Upstream HTTP {reply.status_code}.")
            return reply.json(parse_float=Decimal)
        except (requests.RequestException, ValueError) as exc:
            raise Unavailable("Upstream connection or response failed.") from exc

    def rpc(self, method, *params, path=""):
        reply = self.post(path, {"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)})
        if reply.get("error"):
            raise RPCError(method, reply["error"].get("code"))
        if "result" not in reply:
            raise Unavailable(f"Incomplete {method} response.")
        return reply["result"]

    def batch(self, calls):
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
                if i not in items or "result" not in items[i] or items[i].get("error"):
                    raise Unavailable(f"Incomplete {method} result.")
                output.append(items[i]["result"])
        return output


def providers(key):
    prefix = f"SWAP_{key.upper()}_RPC_"
    urls = [os.environ[prefix + side] for side in ("A", "B")]
    parsed = [urlsplit(url) for url in urls]
    if urls[0].rstrip("/") == urls[1].rstrip("/") or (
        network() == "main"
        and (
            parsed[0].hostname == parsed[1].hostname
            or (
                any(p.scheme != "https" for p in parsed)
                and not (key == "qbit" and {p.hostname for p in parsed} == {"qbit-node", "qbit-observer"})
            )
        )
    ):
        raise Unavailable("Configure two independent source RPC providers.")
    return tuple(
        Endpoint(url, json.loads(os.getenv(prefix + "HEADERS_" + side, "{}")))
        for url, side in zip(urls, ("A", "B"))
    )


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

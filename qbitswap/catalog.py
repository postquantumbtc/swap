"""Network identities, issuer allowlist and exact quote arithmetic."""

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, replace
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from threading import Lock

import requests
from embit import networks, script
from eth_utils import is_address, is_checksum_address
from solders.pubkey import Pubkey
from tronpy.keys import to_base58check_address


class Problem(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Asset:
    symbol: str
    decimals: int
    price_id: str
    contract: str = ""


@dataclass(frozen=True)
class Chain:
    name: str
    family: str
    identity: str
    assets: tuple


BTC = Asset("BTC", 8, "bitcoin")
ETH = Asset("ETH", 18, "ethereum")
QBIT = Asset("QBIT", 8, "")


def token(symbol, address):
    return Asset(symbol, 6, {"USDC": "usd-coin", "USDT": "tether"}[symbol], address)


CHAINS = {
    "bitcoin": Chain(
        "Bitcoin", "bitcoin", "000000000019d6689c085ae165831e934ff763ae46a2a6c172b3f1b60a8ce26f", (BTC,)
    ),
    "ethereum": Chain(
        "Ethereum",
        "evm",
        "1",
        (
            ETH,
            token("USDT", "0xdac17f958d2ee523a2206206994597c13d831ec7"),
            token("USDC", "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"),
        ),
    ),
    "bsc": Chain("BNB Smart Chain", "evm", "56", (Asset("BNB", 18, "binancecoin"),)),
    "base": Chain("Base", "evm", "8453", (ETH, token("USDC", "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"))),
    "arbitrum": Chain(
        "Arbitrum One", "evm", "42161", (ETH, token("USDC", "0xaf88d065e77c8cc2239327c5edb3a432268e5831"))
    ),
    "solana": Chain(
        "Solana",
        "solana",
        "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d",
        (
            Asset("SOL", 9, "solana"),
            token("USDT", "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"),
            token("USDC", "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"),
        ),
    ),
    "tron": Chain(
        "TRON",
        "tron",
        "00000000000000001ebf88508a03865c71d452e25f4d51194196a1d22b6653dc",
        (Asset("TRX", 6, "tron"), token("USDT", "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t")),
    ),
}
QBIT_GENESIS = {
    "main": "0000072e42966adef84443a521477bfa0113e1c6329d1248aef34836b37d7d10",
    "aden": "0001480589d1675d1b28aca2f2e5e624d2b322f1609b177476ae1fae0794c0d6",
    "regtest": "4a727c5d8126acad7cb4ac4dc93ca477aa6801f3bdc65feb9c4e0fd76a0eb1e7",
}


def one_way():
    return os.getenv("SWAP_MODE") == "to_qbit"


def network():
    name = os.getenv("SWAP_NETWORK", "main")
    if name not in QBIT_GENESIS:
        raise ValueError("Unknown Qbitcoin network.")
    return name


def catalog():
    if network() == "main":
        return CHAINS
    if network() == "regtest" and not os.getenv("SWAP_TEST_REGISTRY"):
        return {
            "bitcoin": replace(
                CHAINS["bitcoin"], identity="0f9188f13cb7b2c71f2a335e3a4fc328bf5beb436012afca590b1a11466e2206"
            )
        }
    # A rehearsal deployment explicitly pins its source test chains and test mints.
    path = Path(os.getenv("SWAP_TEST_REGISTRY") or "/etc/swap/test-registry.json")
    if network() == "aden" and not path.exists():
        return {}
    config = json.loads(path.read_text())
    if set(config) != set(CHAINS):
        raise ValueError("Configure all seven test networks.")
    result = {}
    for key, chain in CHAINS.items():
        row = config[key]
        if not row["identity"] or str(row["identity"]) in {c.identity for c in CHAINS.values()}:
            raise ValueError("Configure independent source test networks.")
        assets = tuple(
            replace(a, contract=address(key, row["tokens"][a.symbol])) if a.contract else a
            for a in chain.assets
        )
        if len({a.contract for a in assets}) != len(assets):
            raise ValueError("Each test token needs a unique contract on its network.")
        result[key] = replace(chain, identity=str(row["identity"]), assets=assets)
    return result


def find_asset(chain, symbol):
    if chain == "qbit" and symbol == "QBIT":
        return QBIT
    for asset in catalog().get(chain, Chain("", "", "", ())).assets:
        if asset.symbol == symbol:
            return asset
    raise Problem("Choose a supported network and asset.")


def amount_units(text, decimals):
    if (
        not isinstance(text, str)
        or len(text) > 80
        or not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", text)
    ):
        raise Problem("Enter a positive decimal amount.")
    whole, _, fraction = text.partition(".")
    if len(fraction) > decimals:
        raise Problem("The amount has too many decimal places.")
    units = int(whole + fraction.ljust(decimals, "0"))
    if not 0 < units < 10**76:
        raise Problem("The amount is outside the supported range.")
    return units


def display(units, decimals=8):
    whole, part = divmod(int(units), 10**decimals)
    return (f"{whole}.{part:0{decimals}d}").rstrip("0").rstrip(".") if decimals else str(whole)


def bitcoin_network():
    return networks.NETWORKS[{"main": "main", "aden": "test", "regtest": "regtest"}[network()]]


def address(chain, value):
    if not isinstance(value, str) or not 12 <= len(value) <= 120 or value != value.strip():
        raise Problem("Enter a valid address for the selected network.")
    try:
        if chain == "qbit":
            from embit import bech32

            hrp = {"main": "qbc", "aden": "aden", "regtest": "qbcrt"}[network()]
            version, program = bech32.decode(hrp, value)
            if version == 2 and program is not None and len(program) == 32:
                return value.lower()
            raise ValueError()
        if chain == "bitcoin":
            decoded = script.address_to_scriptpubkey(value)
            encoded = decoded.address(bitcoin_network())
            if value != encoded and not (
                decoded.script_type() in ("p2wpkh", "p2wsh", "p2tr") and value == encoded.upper()
            ):
                raise ValueError()
            return encoded
        if chain == "solana":
            return str(Pubkey.from_string(value))
        if chain == "tron":
            if not value.startswith("T") or to_base58check_address(value) != value:
                raise ValueError()
            return value
        if chain in CHAINS and CHAINS[chain].family == "evm" and is_address(value) and value.startswith("0x"):
            if int(value, 16) and (value == value.lower() or is_checksum_address(value)):
                return value.lower()
    except Exception:
        pass
    raise Problem("Enter a valid address for the selected network.")


_PRICE_IDS = sorted({asset.price_id for chain in CHAINS.values() for asset in chain.assets if asset != BTC})
_price_lock = Lock()
_prices = {}
_next_price_request = 0.0


def _refresh_prices(now):
    key = os.getenv("COINGECKO_PRO_API_KEY")
    host = "pro-api" if key else "api"
    headers = {"x-cg-pro-api-key": key} if key else {}
    reply = requests.get(
        f"https://{host}.coingecko.com/api/v3/simple/price",
        headers=headers,
        params={
            "ids": ",".join(_PRICE_IDS),
            "vs_currencies": "btc",
            "precision": "full",
            "include_last_updated_at": "true",
        },
        timeout=8,
    )
    reply.raise_for_status()
    prices = reply.json(parse_float=Decimal)
    for price_id in _PRICE_IDS:
        try:
            price = prices[price_id]
            rate, updated = Decimal(price["btc"]), int(price["last_updated_at"])
        except (KeyError, ValueError, TypeError, ArithmeticError):
            continue
        if not rate.is_finite() or rate <= 0 or updated > now:
            continue
        previous = _prices.get(price_id)
        if previous is None or updated >= previous[1]:
            _prices[price_id] = rate, updated


def cross_rate(asset, now):
    if asset.symbol == "BTC":
        return Decimal(1), now
    global _next_price_request
    started = time.monotonic()
    with _price_lock:
        if time.monotonic() >= _next_price_request:
            try:
                _refresh_prices(now)
            except (requests.RequestException, ValueError):
                pass
            _next_price_request = time.monotonic() + 30
        price = _prices.get(asset.price_id)
        if price and 0 <= now + int(time.monotonic() - started) - price[1] <= 120:
            return price
    raise Problem("A fresh BTC exchange rate is unavailable for this asset.", 503)


def gross_per_unit(asset, rate):
    # QBIT base units per source base unit at 1 QBIT = 1,000 Satoshi.
    return Fraction(rate) * 10**13 / 10**asset.decimals


NET_SHARE = Fraction(999, 1000)


def proceeds(units, asset, rate):
    gross = units * gross_per_unit(asset, rate)
    net = int(gross * NET_SHARE)
    if not 0 < net <= 21_000_000 * 10**8:
        raise Problem("The amount is outside the QBIT payment range.")
    return int(gross), net


def asset_proceeds(qbit_units, asset, rate):
    if not 0 < qbit_units <= 21_000_000 * 10**8:
        raise Problem("The amount is outside the QBIT payment range.")
    gross = qbit_units / gross_per_unit(asset, rate)
    net = int(gross * NET_SHARE)
    if not 0 < net < 10**78:
        raise Problem("The amount is outside the receiving asset's payment range.", 422)
    return int(gross), net


def delivery_fee(chain):
    if chain == "bitcoin":
        name, default = "SWAP_BTC_MAX_FEE_SAT", 100000
    elif chain == "solana":
        name, default = "SWAP_SOLANA_FEE_RESERVE_LAMPORTS", 3000000
    elif chain == "tron":
        name, default = "SWAP_TRON_FEE_LIMIT_SUN", 100000000
    else:
        name, default = f"SWAP_{chain.upper()}_MAX_FEE_WEI", 10**16
    fee = int(os.getenv(name, str(default)))
    if fee <= 0:
        raise Problem("The network delivery fee reserve is unavailable.", 503)
    return fee


def max_payment_units(capacity, asset, rate):
    per_unit = gross_per_unit(asset, rate) * NET_SHARE
    # floor(units * per_unit) must be strictly below capacity + 1.
    return ((capacity + 1) * per_unit.denominator - 1) // per_unit.numerator


def timestamp():
    return int(time.time())


def registry_id():
    routes = catalog()
    if network() == "aden" and not routes:
        return "aden:awaiting-source-registry:" + QBIT_GENESIS["aden"]
    # Bind each ledger to its Qbitcoin genesis and external token registry.
    identity = (network(), routes, QBIT_GENESIS[network()])
    return hashlib.sha256(repr(identity).encode()).hexdigest()

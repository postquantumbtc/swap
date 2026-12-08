"""Prepare a private Compose env file from the two-network RPC bundle."""

import argparse
import json
import math
import os
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

CHAINS = ("BITCOIN", "ETHEREUM", "BSC", "BASE", "ARBITRUM", "SOLANA", "TRON")
TATUM_TEST_ENDPOINTS = {
    "https://bitcoin-testnet4.gateway.tatum.io",
    "https://bsc-testnet.gateway.tatum.io",
    "https://base-sepolia.gateway.tatum.io",
    "https://arbitrum-one-sepolia.gateway.tatum.io",
}


def https_host(url, key):
    host = urlsplit(url).hostname
    if (
        not url.startswith("https://") or not host or "${" in url or "YOUR_" in url
        or any(c.isspace() for c in url)
    ):
        raise ValueError(f"Supply a complete HTTPS URL for {key}.")
    return host.rstrip(".")


def prepare(network, source, destination):
    if source.resolve() == destination.resolve():
        raise ValueError("Choose a separate output file.")
    prefix = {"main": "MAINNET_", "aden": "ADEN_"}[network]
    values = {}
    for line in source.read_text().splitlines():
        key, sep, value = line.strip().partition("=")
        if not sep or not (key.startswith(prefix + "SWAP_") or key == "TATUM_TESTNET_API_KEY"):
            continue
        if key in values:
            raise ValueError(f"Duplicate entry for {key}.")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value

    lines = []
    for chain in CHAINS:
        hosts = set()
        endpoints = [(f"SWAP_{chain}_RPC_", side) for side in "AB"]
        trace = f"SWAP_{chain}_TRACE_RPC_"
        for side in "AB":
            if values.get(prefix + trace + side):
                if chain not in ("ETHEREUM", "BSC", "BASE", "ARBITRUM"):
                    raise ValueError(f"A trace endpoint requires an EVM network, received {chain}.")
                endpoints.append((trace, side))
        for base, side in endpoints:
            key = prefix + base + side
            url = values.get(key, "")
            host = https_host(url, key)
            if host in hosts:
                raise ValueError(f"Choose distinct providers for {chain}.")
            hosts.add(host)
            header_key = base + "HEADERS_" + side
            try:
                headers = json.loads(values.get(prefix + header_key, "{}"))
            except ValueError:
                raise ValueError(f"Invalid headers for {key}.") from None
            if not isinstance(headers, dict) or not all(isinstance(v, str) for v in headers.values()):
                raise ValueError(f"Invalid headers for {key}.")
            tatum_key = values.get("TATUM_TESTNET_API_KEY", "")
            tatum_test = network == "aden" and url.rstrip("/") in TATUM_TEST_ENDPOINTS
            if tatum_test and tatum_key:
                if "YOUR_" in tatum_key or "${" in tatum_key:
                    raise ValueError("Replace or remove the Tatum key placeholder.")
                headers.setdefault("x-api-key", tatum_key)
            # These public gateways share quotas across chains or need spaced history reads.
            default_interval = {"api.zan.top": 0.5, "solana-devnet.api.onfinality.io": 6}.get(host, 0)
            if tatum_test:
                default_interval = 0.5 if any(h.lower() == "x-api-key" for h in headers) else 13
            interval_key = base + "INTERVAL_" + side
            try:
                interval = float(values.get(prefix + interval_key, default_interval))
                if not math.isfinite(interval) or interval < 0:
                    raise ValueError
            except ValueError:
                raise ValueError(f"Invalid request interval for {key}.") from None
            lines.extend(
                (
                    base + side + "=" + url,
                    header_key + "=" + json.dumps(headers),
                    interval_key + "=" + str(interval),
                )
            )

    for key in ("SWAP_BITCOIN_ESPLORA", "SWAP_BITCOIN_ESPLORA_FALLBACK"):
        url = values.get(prefix + key, "")
        if url:
            https_host(url, prefix + key)
            lines.append(key + "=" + url)

    fd, name = tempfile.mkstemp(dir=destination.parent, prefix=".external-rpc-")
    try:
        with os.fdopen(fd, "w") as output:
            output.write("\n".join(lines) + "\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, destination)
    finally:
        Path(name).unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("network", choices=("main", "aden"))
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        prepare(args.network, args.source, args.destination)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"{exc}\n")

# QBIT Swap

Swap any supported asset for native QBIT, or send native QBIT and receive the selected asset in your own wallet. The fixed rate is **1 QBIT = 1,000 Satoshi**. The service deducts a 0.1% fee. Sending 0.001 BTC delivers 99.9 QBIT. Sending 100 QBIT delivers 0.000999 BTC. The customer pays the sending network fee. The project pays delivery and approved refund fees.

| Network | Accepted assets | Deposit finality |
| --- | --- | --- |
| Bitcoin | BTC | Six confirmations |
| Ethereum | ETH, USDT, USDC | Finalized block |
| BNB Smart Chain | BNB | Finalized block |
| Base | ETH, USDC | L2 finalized against Ethereum |
| Arbitrum One | ETH, USDC | L2 finalized against Ethereum |
| Solana | SOL, USDT, USDC | Finalized slot |
| TRON | TRX, USDT | Solidified block |

Select the external token and network. Use the arrows to choose which asset to send, then enter the amount and a receiving address on the destination network. Review and accept the quote. Send the exact amount in one transfer to the order's deposit address and save the private tracking link. BTC and QBIT deposits have 60 minutes to enter a block. Other deposits have 15 minutes. Confirmations can finish after the deadline. Late, incorrect or additional payments enter operator review. The operator verifies the payer and return address before returning an approved deposit in full on its original network.

The registry pins issuer contract and mint addresses. Both source providers verify the token precision. Stablecoin quotes use the BTC market rate for the actual asset. Non-BTC quotes require a positive CoinGecko price updated within 120 seconds. The calculation uses exact arithmetic and rounds the net payment down to the receiving asset's smallest unit. The default minimum QBIT amount of 5,673 QBIT satoshis follows Core's ML-DSA relay policy. Set `SWAP_MIN_PAYOUT_SAT` to match a customized node. [Circle contracts](https://developers.circle.com/stablecoins/usdc-contract-addresses) · [Tether protocols](https://tether.to/en/supported-protocols/) · [CoinGecko price API](https://docs.coingecko.com/reference/simple-price)

The next planned networks are OP Mainnet, Polygon PoS and Avalanche C-Chain, followed by Litecoin, Dogecoin and XRP Ledger. Each addition needs its own network identity, deposit recognition, finality policy, signing support and confirmed payment and refund rehearsal.

## Run the service

The web image listens on port 8080. A standalone image serves the interface and asset catalog with trading closed.

```sh
docker build -t qbit-swap:local .
docker run --rm -p 127.0.0.1:8080:8080 qbit-swap:local
```

For settlement, run the supplied Compose stack. It includes PostgreSQL with a persistent volume, schema initialization, a web process with limited database privileges, a watcher, and a private signer. Each deployment uses a separate database, source signer seed and Qbitcoin Core wallet. Back up the PostgreSQL ledger, source seed and Core wallet together. For CapRover, use the same image and commands for the web, watcher and signer services. Expose only the web service. [Qbitcoin wallet integration](https://github.com/postquantumbtc/qbitcoin/blob/main/doc/qbitcoin-integration.md)

1. Set separate random database passwords in `.env` as `SWAP_DB_PASSWORD` and `SWAP_WEB_DB_PASSWORD`. Set `SWAP_NETWORK` to `main`, `aden` or `regtest`. Keep the public test registry in `config/`. The application container runs as UID and GID 65534 and needs read and traverse access to that directory. Keep credentials in `secrets/`, outside Git and the image.
2. In `secrets/sources.env`, configure two independently operated RPC endpoints per chain. The variables are `SWAP_<CHAIN>_RPC_A` and `SWAP_<CHAIN>_RPC_B` for `BITCOIN`, `ETHEREUM`, `BSC`, `BASE`, `ARBITRUM`, `SOLANA` and `TRON`. Optional `SWAP_<CHAIN>_RPC_HEADERS_A` and `_B` contain JSON header objects. Mainnet and Aden require independent HTTPS hosts for external networks. Each worker checks the configured network identity. Both providers must agree on the same block and transfer before settlement.
3. In `secrets/signer.env`, set `QBIT_RPC_URL`, `QBIT_RPC_USER`, `QBIT_RPC_PASSWORD`, and `QBIT_WALLET` for a dedicated funded Core wallet on the private network. Provide a backed-up, cryptographically generated 64-byte source seed as 128 hex characters in `secrets/source-seed.hex`, readable by the signer container user (UID 65534). The signer derives deposit keys and a fee/refund account at index zero per network. Its Core RPC account needs wallet funding, PSBT signing, transaction lookup and broadcast access. The public web process receives separate database credentials.
4. Run `docker compose up --build -d`. Use `docker compose exec signer python -m qbitswap inventory` to see treasury addresses, recorded balances in base units and their observation times. Fund source fee/refund accounts and the QBIT payout wallet. Set `SWAP_ORDER_LIMIT_SAT`, `SWAP_DAILY_LIMIT_SAT` and `SWAP_FEE_RESERVE_SAT` in QBIT satoshis. The daily volume limit covers a rolling 24 hours. The fee reserve must cover a real ML-DSA payout at the configured `SWAP_QBIT_FEE_SAT_VB`. The default fee rate is 1 QBIT sat/vB. Test this amount on Aden. Optional `COINGECKO_PRO_API_KEY` selects the Pro endpoint.

To load a combined RPC bundle, run the following command in each deployment directory. Choose `main` or `aden` for that deployment. The bundle uses `MAINNET_SWAP_<CHAIN>_RPC_A` or `ADEN_SWAP_<CHAIN>_RPC_A` and the corresponding B keys. The command creates a private worker configuration for the selected network. Compose 2.30 or newer loads it on the watcher and signer. Qbitcoin node settings come from `secrets/sources.env`.

```sh
python3 deploy/prepare_rpc_env.py aden /secure/qbit-swap.env secrets/external-rpc.env
```

The bundle can include provider-specific JSON header objects under the matching prefixed `RPC_HEADERS_A` and `RPC_HEADERS_B` keys. An optional `TATUM_TESTNET_API_KEY` supplies the `x-api-key` header for the Bitcoin Testnet4, BSC Testnet, Base Sepolia and Arbitrum Sepolia Tatum gateways on Aden. The prepared file spaces individual requests to ZAN, these Tatum gateways and OnFinality Devnet. Override the seconds per request with the matching `RPC_INTERVAL_A` or `RPC_INTERVAL_B` key. A positive interval sends batch items individually and shares the provider's cooldown across that worker's chains. Recreate the watcher and signer to load changed endpoints.

An EVM side can use a dedicated HTTPS provider for native transfer traces. For example, set `ADEN_SWAP_ARBITRUM_RPC_A` to the official Sepolia RPC and `ADEN_SWAP_ARBITRUM_TRACE_RPC_A` to a trace provider. The trace connection has its own `TRACE_RPC_HEADERS_A` and `TRACE_RPC_INTERVAL_A`. The worker checks its chain ID and matches the block hash and ordered transactions against the primary RPC. The independent B side must produce the same transfer records. Contract reads, fee estimates and signed transactions use the primary connection. [Arbitrum RPC endpoints](https://docs.arbitrum.io/arbitrum-essentials/reference/node-providers)

Bitcoin endpoints must support full blocks, transaction indexing and UTXO lookup. Set `SWAP_BITCOIN_ESPLORA` on the signer to the base URL of a managed Esplora API for indexed UTXO discovery. The signer verifies each candidate through Bitcoin RPC. An optional `SWAP_BITCOIN_ESPLORA_FALLBACK` supplies a second index during a timeout, connection failure, rate limit or server error. The signer verifies the backup index’s genesis hash before using its UTXOs. Both index URLs can also be set in the network-prefixed bundle. With a dedicated node the signer can use `scantxoutset`. [Esplora API](https://github.com/Blockstream/esplora/blob/master/API.md)

EVM endpoints need batched historical balance/nonce queries, finalized block tags, ERC-20 logs and Geth `callTracer` support. When a provider only supports transaction tracing, the watcher traces every transaction in the block and rechecks the canonical block hash. Token log queries split into smaller ranges if the provider reports a range limit. Solana providers need finalized signature and transaction history for legacy, v0 and v1 transactions. TRON providers need Solidity HTTP API block, receipt and internal-transfer data plus the FullNode broadcast API. Choose plans with enough history for the longest expected outage. [Arbitrum integration](https://developer.arbitrum.io/launch-arbitrum-chain/integrations/exchange-integration-checklist) · [Solana RPC](https://solana.com/docs/rpc) · [TRON integration](https://developers.tron.network/docs/exchangewallet-integrate-with-the-tron-network)

## Rehearsal and opening

Set `SWAP_OPEN=1` and `SWAP_MODE=to_qbit` to accept external deposits and pay native QBIT. The catalog lists routes with an available deposit address and no reconciliation incident. Opening also requires a healthy, funded QBIT payment wallet, configured limits and capacity after fees. This mode can open before funded Aden rehearsals. External treasuries will need gas and the relevant assets for any operator-approved source refunds. The API disables quotes and new orders paying with QBIT, including acceptance of earlier reverse quotes. Customers can continue tracking orders already accepted.

A preview or quote requests a check of its selected source network through PostgreSQL. The private watcher verifies both providers’ network identity, configured tokens, finality and the hash and time of their common finalized block. Requests for the same network share one check across web processes. Successful checks last 30 seconds. A failed check pauses that route for five seconds or the provider’s retry interval. A request can wait up to 25 seconds for verification. The public catalog and order tracking use local data.

Accepting an order checks the proof again and commits the finalized starting height and hash together with the address and QBIT reservation before returning the address or QR code. The watcher starts at the following block. It checks active addresses about every 15 seconds and reconciles paid, expired, refunded and review addresses about every 15 minutes. Each address retains its covered height, hash and checkpoints across restarts. Replay after an outage runs in batches. A fork rewinds the affected address to a shared ancestor. A signed transfer on the lost branch or loss of all known ancestors places the network under operator review. Orders from the previous release resume at the last block the old watcher covered.

The signer independently verifies the actual transfer on both source providers immediately before signing and again before broadcast. The QBIT wallet continues reporting its spendable balance. In one-way mode, external treasury balances are read for an explicit inventory refresh or an operation that needs to check funds reserved for an earlier reverse order. For example, `python -m qbitswap inventory --refresh ethereum` refreshes the Ethereum treasury. Add `--index 3` to refresh deposit address index 3.

For Aden rehearsals, copy `deploy/aden-registry.json` to `config/test-registry.json`. It pins Bitcoin Testnet4, Ethereum Sepolia, BSC Testnet, Base Sepolia, Arbitrum Sepolia, Solana Devnet and TRON Nile. The registry includes Circle's test USDC deployments. Each USDT entry represents the test asset published by Aave on Sepolia, Orca on Solana Devnet or the Nile faucet on TRON. Each reader checks the network identity and six-decimal token precision. [Circle test contracts](https://developers.circle.com/stablecoins/usdc-contract-addresses) · [Aave Sepolia address book](https://github.com/aave-dao/aave-address-book/blob/main/src/AaveV3Sepolia.sol) · [Orca Devnet mints](https://github.com/orca-so/typescript-sdk/blob/main/src/constants/devnet/tokens.ts) · [Nile test tokens](https://nileex.io/join/getJoinPage)

After funding the Aden payment wallet and the external test treasuries, set `SWAP_OPEN=1` on the rehearsal web process. For each network and asset, complete an exact payment and an operator-approved incorrect-amount refund in each direction. Export the confirmed transaction references and import them into the mainnet ledger.

For private regtest, the order and daily limits can both be set to `2100000000000000` QBIT satoshis (the QBIT supply ceiling) to exercise amounts up to the funded test wallet's available balance. For example, 0.01 BTC delivers 999 QBIT, and 0.02 BTC delivers 1,998 QBIT. Fund mature outputs large enough for those payouts and set a sufficient fee reserve. Estimates show the conversion as well as the current maximum input when capacity is lower. Accepting a quote rechecks outstanding reservations, the rolling daily volume and available funds under the treasury lock.

```sh
docker compose exec -T signer python -m qbitswap export-rehearsals > aden-rehearsals.json
# On mainnet, mount the reviewed report in config/ and import it.
docker compose exec signer python -m qbitswap import-rehearsals /etc/swap/aden-rehearsals.json
```

The first bidirectional mainnet opening (`SWAP_MODE=both`, the default) requires `SWAP_OPEN=1`, confirmed Aden rehearsals in both directions for every pair, configured limits, fresh checkpoints and available deposit addresses on Qbitcoin and all seven external networks. Each external treasury needs the payout asset and its delivery fee. These checks also apply when enabling reverse swaps after a QBIT-only opening. The Core wallet needs spendable QBIT for payouts and fees. After opening, a stale or inconsistent source network pauses its own routes. Core checks signing availability and recent block production. Core validates the permissionless PoNW chain on each network. The block-one reserve can first be spent in block 101 on both mainnet and Aden. Recreate the web, watcher and signer processes together when changing swap mode. Setting `SWAP_OPEN=0` closes new orders while the workers continue settling existing deposits. [Qbitcoin issuance and maturity](https://github.com/postquantumbtc/qbitcoin/blob/main/doc/qbitcoin-networks.md)

## Operations

The direction switch exchanges the paying and receiving assets. For API clients, send `direction: "from_qbit"` to quote a native QBIT deposit. The default is `to_qbit`. `chain` and `asset` always identify the external asset. The amount uses the paying asset's decimals. Read `pay_asset`, `receive_asset`, `gross_amount`, `fee_amount` and `net_amount` from the response. The rate and fee use exact arithmetic in both directions.

Each QBIT deposit uses a new address in the dedicated Core wallet, a 60-minute payment window and six confirmations on two independently validating Core nodes. Set `SWAP_QBIT_RPC_A` and `SWAP_QBIT_RPC_B` on the watcher and signer. Set `QBIT_FUNDING_ADDRESS` on the signer to the permanent liquidity address owned by `QBIT_WALLET`. Reverse orders reserve the actual receiving asset and its native delivery fee from the index-zero treasury. Stablecoins require a separate native gas balance. Configure fee ceilings consistently in the web and signer environments. Treasury funding and signed customer payouts are private operator responsibilities.

For CapRover, run a separate Compose project, ledger, source seed and private Core wallet for each network. The `deploy/core.compose.yaml` overlay connects each dedicated payment node and its observer to the project's P2P service. Keep the protected configuration, data volumes and backups under the corresponding deployment. The public gateway takes `SWAP_MAIN_BACKEND` and `SWAP_ADEN_BACKEND` as fixed private HTTP origins. Mainnet uses `/`; Aden uses `/aden/`. An Aden deployment can connect its native wallet before its external test registry is installed. All quotes remain closed until the external networks, funds and trading configuration are ready. Re-run database initialization and restart workers after installing the first registry. Bidirectional swaps require independent source liquidity on both deployments. The mainnet rehearsal import includes confirmed payouts and refunds in each direction for every pair.

Run private commands with `docker compose exec signer python -m qbitswap` followed by one of the commands below.

| Command | Action |
| --- | --- |
| `status` | Show QBIT availability, per-network quote check expiry, scheduled address scans, network checkpoints for bidirectional mode, incidents and outstanding transactions |
| `inventory [--refresh CHAIN] [--index INDEX]` | Show cached balances and observation times, or refresh one account through both providers |
| `review` | List finalized deposits awaiting a refund decision |
| `approve-refund DEPOSIT_ID [--address ADDRESS]` | Queue the full actual amount to the recorded return address. Supply a verified address for deposits without one |
| `gas CHAIN INDEX NATIVE_ASSET AMOUNT` | Fund a deposit address from the fee account for sweeping or TRON activation |
| `sweep CHAIN INDEX ASSET AMOUNT` | Collect an available balance into that chain's project treasury |
| `retry-source OUTGOING_ID` | Replace a verifiably failed or expired source transaction, preserving its signed history |

For a reviewed deposit, verify the payer's control or custodial withdrawal record and confirm the return address privately with them. A transfer can originate from an exchange or contain multiple Bitcoin inputs. Orders created with a return address retain that destination. Approval records the destination for the individual deposit. Refunds spend from the pooled source treasury. Maintain sufficient assets by sweeping deposits and keeping gas available. On EVM and TRON leave enough native balance for a sweep fee or use the gas command. On Solana the treasury pays fees and creates the recipient's associated token account when needed. The Bitcoin signer can add treasury fee inputs to a sweep. Fee controls include `SWAP_BTC_FEE_SAT_VB`, `SWAP_BTC_MAX_FEE_SAT`, `SWAP_<EVM_CHAIN>_MAX_FEE_WEI` and `SWAP_TRON_FEE_LIMIT_SUN`.

The signer commits signed bytes and transaction ID before broadcast. Retries reuse the committed bytes. A canonical source-chain rollback cancels an unbroadcast payment and rechecks the deposit. A rollback affecting a signed payment pauses the affected network for operator reconciliation. Compare archived transfers, payment IDs and wallet balances before resolving an incident. Keep the address pool and ledger when restarting.

## HTTP API

All amounts in public requests and responses are decimal strings. Times are Unix seconds. The four operations share the `/api/v1` prefix. Errors return an HTTP status and an English `error` message.

| Method | Path | Input or result |
| --- | --- | --- |
| GET | `/assets` | Networks, assets, network identity label, rate, commission and trading availability |
| POST | `/quotes` | Send `chain`, `asset`, `amount` and `recipient`. Set `direction` to `from_qbit` to pay with QBIT. The response includes a quote ID, private tracking key, price timestamp, gross amount, fee, net amount and deadline. Existing clients can also send `refund_address`. For a price preview, send `chain`, `asset`, `amount` and the chosen direction to `/quotes?preview=1` |
| POST | `/orders` | Send `quote_id` and the tracking key as a Bearer token. Repeating acceptance returns the same address and order |
| GET | `/orders/{id}` | Supply the same Bearer token to retrieve the deposit QR, observed transfers, settlement status, transaction ID and QBIT explorer link |

## Tests

Install `requirements.txt` and `pytest` in a Python 3.12 environment. Set `TEST_DATABASE_URL` to a disposable PostgreSQL database. Tests create and remove independent schemas. Run `python -m pytest -q tests`. For the real-node rehearsal set `BITCOIND` to Bitcoin Core's daemon and `QBITD` to a Qbitcoin Core daemon built with `-DBUILD_TESTS=ON`. The test starts independent Bitcoin peers and a Qbitcoin regtest node with temporary wallets. It verifies the full payout, restart after a lost broadcast reply and a complete BTC refund. The other 13 routes exercise real regtest QBIT delivery and source refund signing against controlled RPC histories. Additional cases cover issuer-token filtering, finality disagreements, reorganization, capacity and concurrent requests. Install Playwright and set `SWAP_TEST_CHROME` to a Chromium executable to exercise QR display and private-link recovery in a browser.

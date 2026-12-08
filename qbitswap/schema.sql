CREATE TABLE IF NOT EXISTS deployment (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    registry text NOT NULL,
    spendable bigint NOT NULL DEFAULT 0,
    observed bigint NOT NULL DEFAULT 0,
    healthy boolean NOT NULL DEFAULT false,
    activated boolean NOT NULL DEFAULT false
);
ALTER TABLE deployment ADD COLUMN IF NOT EXISTS to_qbit_activated boolean NOT NULL DEFAULT false;
CREATE TABLE IF NOT EXISTS networks (
    chain text PRIMARY KEY,
    height bigint,
    block_hash text,
    block_time bigint,
    observed bigint NOT NULL DEFAULT 0,
    incident boolean NOT NULL DEFAULT false
);
CREATE TABLE IF NOT EXISTS checkpoints (
    chain text NOT NULL REFERENCES networks,
    height bigint NOT NULL,
    hash text NOT NULL,
    time bigint NOT NULL,
    PRIMARY KEY(chain, height)
);
CREATE TABLE IF NOT EXISTS route_checks (
    chain text PRIMARY KEY REFERENCES networks, requested boolean NOT NULL DEFAULT false,
    valid_until bigint NOT NULL DEFAULT 0, height bigint, hash text, block_time bigint
);
CREATE TABLE IF NOT EXISTS rehearsals (
    chain text NOT NULL, symbol text NOT NULL, evidence text NOT NULL, PRIMARY KEY(chain,symbol)
);
CREATE TABLE IF NOT EXISTS addresses (
    chain text NOT NULL, idx integer NOT NULL CHECK (idx > 0), address text NOT NULL,
    PRIMARY KEY(chain,idx), UNIQUE(chain,address)
);
CREATE TABLE IF NOT EXISTS quotes (
    id uuid PRIMARY KEY, secret bytea NOT NULL, chain text NOT NULL, symbol text NOT NULL,
    units numeric(78,0) NOT NULL CHECK (units>0), gross bigint NOT NULL, net bigint NOT NULL CHECK (net>0),
    rate numeric NOT NULL, priced_at bigint NOT NULL, created bigint NOT NULL, deadline bigint NOT NULL,
    recipient text NOT NULL, refund text
);
ALTER TABLE quotes ALTER COLUMN refund DROP NOT NULL;
ALTER TABLE quotes ADD COLUMN IF NOT EXISTS direction text NOT NULL DEFAULT 'to_qbit' CHECK (direction IN ('to_qbit','from_qbit'));
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='quotes' AND column_name='net' AND data_type='bigint') THEN
        ALTER TABLE quotes ALTER COLUMN gross TYPE numeric(78,0), ALTER COLUMN net TYPE numeric(78,0);
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS orders (
    id uuid PRIMARY KEY REFERENCES quotes, chain text NOT NULL, address text NOT NULL,
    created bigint NOT NULL, reserved bigint NOT NULL CHECK (reserved>=0), state text NOT NULL,
    UNIQUE(chain,address), FOREIGN KEY(chain,address) REFERENCES addresses(chain,address)
);
CREATE INDEX IF NOT EXISTS orders_created ON orders(created);
ALTER TABLE orders ADD COLUMN IF NOT EXISTS gas_reserved numeric(78,0) NOT NULL DEFAULT 0 CHECK(gas_reserved>=0);
ALTER TABLE orders ADD COLUMN IF NOT EXISTS start_height bigint;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS start_hash text;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS scan_height bigint;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS scan_hash text;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS next_scan bigint NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS orders_due ON orders(chain,next_scan,scan_height);
-- The legacy watcher covered every issued address through its committed network checkpoint.
UPDATE orders o SET scan_height=n.height,scan_hash=n.block_hash FROM networks n
WHERE o.chain=n.chain AND o.scan_height IS NULL AND n.height IS NOT NULL AND n.block_hash IS NOT NULL;
CREATE TABLE IF NOT EXISTS order_checkpoints (
    order_id uuid NOT NULL REFERENCES orders, height bigint NOT NULL, hash text NOT NULL,
    PRIMARY KEY(order_id,height)
);
-- Preserve a known ancestor for independently replaying an address migrated from the shared scanner.
INSERT INTO order_checkpoints(order_id,height,hash)
SELECT o.id,c.height,c.hash FROM orders o CROSS JOIN LATERAL
    (SELECT height,hash FROM checkpoints WHERE chain=o.chain AND height<=o.scan_height ORDER BY height LIMIT 1) c
WHERE o.start_height IS NULL AND NOT EXISTS (SELECT 1 FROM order_checkpoints p WHERE p.order_id=o.id)
ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS deposits (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id uuid NOT NULL REFERENCES orders, chain text NOT NULL, reference text NOT NULL,
    symbol text NOT NULL, amount numeric(78,0) NOT NULL CHECK (amount>0),
    height bigint NOT NULL, hash text NOT NULL, time bigint NOT NULL,
    canonical boolean NOT NULL DEFAULT true, state text NOT NULL,
    UNIQUE(chain,reference)
);
CREATE INDEX IF NOT EXISTS deposits_order ON deposits(order_id);
ALTER TABLE deposits ADD COLUMN IF NOT EXISTS review_address text;
CREATE TABLE IF NOT EXISTS outgoing (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, kind text NOT NULL,
    order_id uuid REFERENCES orders, deposit_id bigint REFERENCES deposits, chain text NOT NULL,
    symbol text NOT NULL, destination text NOT NULL, units numeric(78,0) NOT NULL CHECK (units>0),
    source_idx integer NOT NULL DEFAULT 0, state text NOT NULL DEFAULT 'queued',
    raw text, txid text, created bigint NOT NULL, confirmed bigint, retry_after bigint NOT NULL DEFAULT 0,
    checked timestamptz NOT NULL DEFAULT 'epoch'
);
CREATE TABLE IF NOT EXISTS outgoing_history (
    outgoing_id bigint NOT NULL REFERENCES outgoing, txid text NOT NULL, raw text NOT NULL, state text NOT NULL,
    PRIMARY KEY(outgoing_id,txid)
);
CREATE TABLE IF NOT EXISTS payout_inputs (
    prev_txid text NOT NULL, vout integer NOT NULL, outgoing_id bigint NOT NULL REFERENCES outgoing,
    PRIMARY KEY(prev_txid,vout)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_payout ON outgoing(order_id) WHERE kind='payout';
CREATE UNIQUE INDEX IF NOT EXISTS one_refund ON outgoing(deposit_id) WHERE kind='refund';
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_sweep ON outgoing(chain,source_idx,symbol) WHERE kind='sweep' AND state!='confirmed';
CREATE TABLE IF NOT EXISTS custody_balances (
    chain text NOT NULL, idx integer NOT NULL, symbol text NOT NULL, units numeric(78,0) NOT NULL,
    observed bigint NOT NULL, PRIMARY KEY(chain,idx,symbol)
);
CREATE TABLE IF NOT EXISTS treasuries (chain text PRIMARY KEY, address text NOT NULL);
CREATE TABLE IF NOT EXISTS reverse_rehearsals (
    chain text NOT NULL, symbol text NOT NULL, evidence text NOT NULL, PRIMARY KEY(chain,symbol)
);
CREATE OR REPLACE VIEW pending_treasury_transfers AS
SELECT chain,symbol,sum(CASE WHEN source_idx=0 THEN units ELSE 0 END) AS units,count(*) AS jobs
FROM outgoing WHERE chain!='qbit' AND kind!='payout' AND state!='confirmed' GROUP BY chain,symbol;

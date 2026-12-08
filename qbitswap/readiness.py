"""Short-lived, per-ledger quote checks. Only the private watcher contacts source RPCs."""

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .catalog import Problem, catalog, timestamp
from .chains import Point, agree, fresh_block, readers
from .db import connect, verify
from .rpc import RateLimited, Unavailable

CACHE_SECONDS = 30
FAILURE_SECONDS = 5
WAIT_SECONDS = 25
logger = logging.getLogger(__name__)


def cached_point(db, chain, *, request_if_expired=False):
    row = db.execute("SELECT * FROM route_checks WHERE chain=%s", (chain,)).fetchone()
    if row is None:
        raise Problem("The deposit network is not configured.", 503)
    if row["valid_until"] > timestamp():
        if row["height"] is None:
            raise Problem("The deposit network could not be verified. Try again shortly.", 503)
        point = Point(row["height"], row["hash"], row["block_time"])
        if not fresh_block(chain, point, timestamp()):
            raise Problem("The finalized deposit block is stale.", 503)
        return point
    if request_if_expired and not row["requested"]:
        db.execute(
            "UPDATE route_checks SET requested=true WHERE chain=%s AND NOT requested AND valid_until<=%s",
            (chain, timestamp()),
        )
    return None


def request_point(chain):
    deadline = time.monotonic() + WAIT_SECONDS
    with connect() as db:
        db.autocommit = True
        # Commit the demand independently of the caller's quote or reservation.
        while time.monotonic() < deadline:
            point = cached_point(db, chain, request_if_expired=True)
            if point:
                return point
            time.sleep(0.2)
    raise Problem("Deposit network verification is taking longer than expected. Try again shortly.", 503)


def verify_request(chain):
    with connect() as db:
        verify(db)
        if not db.execute(
            "SELECT chain FROM route_checks WHERE chain=%s AND requested FOR UPDATE SKIP LOCKED", (chain,)
        ).fetchone():
            return
        try:
            pair = readers(chain)

            def head(r):
                r.check()
                return r.head()

            with ThreadPoolExecutor(max_workers=2) as pool:
                height = min(pool.map(head, pair))
            point = agree(pair, lambda r: r.point(height))
            if point.height != height or not point.hash or not fresh_block(chain, point, timestamp()):
                raise Unavailable("The finalized block is stale or incomplete.")
        except Exception as exc:
            logger.warning("%s quote verification deferred (%s).", chain, type(exc).__name__)
            delay = exc.retry_after if isinstance(exc, RateLimited) else FAILURE_SECONDS
            db.execute(
                "UPDATE route_checks SET requested=false,height=NULL,hash=NULL,block_time=NULL,valid_until=%s "
                "WHERE chain=%s",
                (timestamp() + delay, chain),
            )
            return
        db.execute(
            "UPDATE route_checks SET requested=false,height=%s,hash=%s,block_time=%s,valid_until=%s WHERE chain=%s",
            (point.height, point.hash, point.time, timestamp() + CACHE_SECONDS, chain),
        )


def serve_requests(stop=None):
    stop = stop or threading.Event()
    pending = {}
    with ThreadPoolExecutor(max_workers=max(1, len(catalog()))) as pool:
        while not stop.is_set():
            try:
                for chain, job in list(pending.items()):
                    if job.done():
                        del pending[chain]
                        job.result()
                with connect() as db:
                    requested = db.execute("SELECT chain FROM route_checks WHERE requested").fetchall()
                for row in requested:
                    chain = row["chain"]
                    if chain not in pending:
                        pending[chain] = pool.submit(verify_request, chain)
            except Exception as exc:
                logger.warning("Quote verification worker waiting (%s).", type(exc).__name__)
            stop.wait(0.5)

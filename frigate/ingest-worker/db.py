import contextlib
import logging
import os
import threading
import time
from datetime import datetime

import psycopg2
import psycopg2.extras
import psycopg2.pool

import config
import profile_config

logger = logging.getLogger(__name__)

# One pooled connection PER THREAD-IN-FLIGHT, rather than one global connection shared by all of
# them.
#
# History: this used to be a single module-level connection guarded by a global lock. The lock was
# added to fix a real production bug -- record_visit/complete_sighting/complete_visit_summary each
# temporarily flip autocommit off to wrap several statements in one transaction, and with a shared
# connection a second thread's own flip could land mid-transaction, raising "set_session cannot be
# used inside a transaction" (or, worse, silently folding an unrelated statement into someone
# else's transaction). The lock closed that hole but made every database call in the process
# mutually exclusive: a single ~350ms semantic search (measured in production) blocked MQTT
# ingestion, all five poll loops, and every other HTTP request for its whole duration.
#
# A pool fixes both properties at once and is strictly better than the lock: each caller gets its
# own connection, so there is no shared transaction state to corrupt (the original bug becomes
# structurally impossible rather than merely guarded against), and independent work runs genuinely
# concurrently up to POSTGRES_POOL_MAX.
_pool = None
# Guards pool CREATION only -- never held while a query runs, unlike the connection lock it
# replaced. Once the pool exists this is uncontended.
_pool_init_lock = threading.Lock()


def _get_pool() -> psycopg2.pool.ThreadedConnectionPool:
    global _pool
    if _pool is None:
        with _pool_init_lock:
            # Re-check inside the lock -- two threads can both see None above and queue here.
            if _pool is None:
                _pool = psycopg2.pool.ThreadedConnectionPool(
                    config.POSTGRES_POOL_MIN,
                    config.POSTGRES_POOL_MAX,
                    host=config.POSTGRES_HOST,
                    port=config.POSTGRES_PORT,
                    dbname=config.POSTGRES_DB,
                    user=config.POSTGRES_USER,
                    password=config.POSTGRES_PASSWORD,
                )
    return _pool


@contextlib.contextmanager
def _checkout_connection(autocommit: bool = True):
    """Borrow a pooled connection for the duration of the block, then hand it back.

    autocommit is set explicitly on every checkout rather than once at connect time, so a
    connection previously used for a transaction (autocommit=False) can never leak that setting
    into an unrelated caller that expects the plain autocommit behaviour.

    psycopg2's ThreadedConnectionPool raises PoolError immediately when every connection is busy,
    which would turn a brief burst (a web-UI grid page requests ~24 thumbnails at once) into hard
    failures. Waiting briefly instead preserves the old lock's "queue until free" behaviour for
    that case, while still allowing real concurrency up to POSTGRES_POOL_MAX.
    """
    pool = _get_pool()
    deadline = time.monotonic() + config.POSTGRES_POOL_WAIT_SECONDS
    while True:
        try:
            conn = pool.getconn()
            break
        except psycopg2.pool.PoolError:
            if time.monotonic() >= deadline:
                logger.error(
                    "Postgres connection pool exhausted (max=%s) after waiting %ss",
                    config.POSTGRES_POOL_MAX, config.POSTGRES_POOL_WAIT_SECONDS,
                )
                raise
            time.sleep(0.05)
    try:
        conn.autocommit = autocommit
        yield conn
    finally:
        # putconn rolls back any still-open transaction before returning the connection to the
        # pool, so an exception mid-transaction can't hand a poisoned connection to the next
        # caller.
        pool.putconn(conn)


def check_connection() -> None:
    """Raise if Postgres isn't reachable. Used by main.py/tests as a readiness probe.

    Replaces the old get_conn(), which returned the single shared connection for callers to use
    directly -- with a pool there is no such long-lived connection to hand out, and returning a
    pooled one would mean handing back an object that has already been released.
    """
    with _checkout_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")


def close_pool() -> None:
    """Close every pooled connection. Only used by tests that need a clean slate."""
    global _pool
    with _pool_init_lock:
        if _pool is not None:
            _pool.closeall()
            _pool = None


def _vector_literal(embedding: list[float] | None) -> str | None:
    # Formats a Python list as a pgvector input literal ("[0.1,0.2,...]") passed through psycopg2
    # as a plain string param and cast with ::vector in SQL -- avoids depending on the separate
    # `pgvector` package's connection-level type adapter (which itself needs the extension already
    # created before it can register, an ordering hazard not worth taking on for a write-mostly,
    # read-never-as-a-list column).
    if embedding is None:
        return None
    if len(embedding) != config.EMBEDDING_DIMENSIONS:
        raise ValueError(
            f"embedding must have {config.EMBEDDING_DIMENSIONS} dimensions, got {len(embedding)}"
        )
    return "[" + ",".join(repr(float(x)) for x in embedding) + "]"


def _execute(query, params=None, fetch=False):
    with _checkout_connection() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(query, params)
            if fetch:
                return cur.fetchall()
    return []


def _current_embedding_dimension(table: str) -> int | None:
    # pgvector stores a vector(N) column's dimension directly as the column's typmod (unlike e.g.
    # varchar, which offsets it) -- -1 means an unconstrained `vector` with no declared dimension,
    # which schema.sql never creates, but is treated as "needs fixing" below rather than assumed.
    rows = _execute(
        f"""
        SELECT atttypmod FROM pg_attribute
        WHERE attrelid = 'yard_stats.{table}'::regclass
          AND attname = 'embedding' AND NOT attisdropped
        """,
        fetch=True,
    )
    if not rows or rows[0]["atttypmod"] <= 0:
        return None
    return rows[0]["atttypmod"]


def _ensure_embedding_dimension() -> None:
    # schema.sql's ADD COLUMN IF NOT EXISTS only sizes a brand-new column correctly -- it's a
    # no-op against a column that already exists at a different dimension (e.g. after switching
    # EMBEDDING_DIMENSIONS to a new embedding model). Widening is deliberately NOT folded into
    # schema.sql as an unconditional ALTER COLUMN TYPE: that statement must clear the column's data
    # (a different model's vectors are an incomparable vector space, so old values can't be kept
    # regardless), which is only safe to run when the dimension is actually changing -- running it
    # unconditionally on every startup would silently wipe every embedding on every restart, even
    # when nothing changed.
    # visit_summaries was missing here (this used to list the now-dropped visit_sightings instead),
    # so an EMBEDDING_DIMENSIONS change never widened its column and every later visit-summary
    # embedding insert would have failed on a dimension mismatch.
    for table in ("sightings", "visit_summaries"):
        current = _current_embedding_dimension(table)
        if current is not None and current != config.EMBEDDING_DIMENSIONS:
            logger.warning(
                "yard_stats.%s.embedding is vector(%d), EMBEDDING_DIMENSIONS is now %d -- "
                "widening the column and clearing existing embeddings (re-run "
                "POST /embeddings/backfill?confirm=true afterwards)",
                table,
                current,
                config.EMBEDDING_DIMENSIONS,
            )
            _execute(
                f"ALTER TABLE yard_stats.{table} ALTER COLUMN embedding "
                f"TYPE vector({config.EMBEDDING_DIMENSIONS}) USING NULL"
            )


def ensure_schema() -> None:
    # schema.sql lives alongside this file and is baked into the image by the Dockerfile's
    # `COPY . .` -- runs on every startup. Every statement in it is CREATE ... IF NOT EXISTS, so
    # this is safe to re-run against an already-initialized database -- a brand new instance just
    # needs `docker compose up`, no manual `psql -f schema.sql` step.
    with open(config.SCHEMA_SQL_PATH) as f:
        schema_sql = f.read()
    # The embedding columns' dimension is a single template placeholder rather than a literal, so
    # switching EMBEDDING_DIMENSIONS (config.py) is a one-line .env change instead of also editing
    # this file -- only affects a brand-new column, see _ensure_embedding_dimension() for widening
    # an existing one.
    schema_sql = schema_sql.replace("__EMBEDDING_DIMENSIONS__", str(config.EMBEDDING_DIMENSIONS))
    with _checkout_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(schema_sql)
    _ensure_embedding_dimension()
    logger.info("Schema ensured from %s", config.SCHEMA_SQL_PATH)


def get_status_breakdown() -> list:
    return _execute(
        """
        SELECT objects, crop_status, ai_status, count(*) AS count
        FROM yard_stats.raw_events
        GROUP BY objects, crop_status, ai_status
        ORDER BY objects, crop_status, ai_status
        """,
        fetch=True,
    )


def get_table_row_counts() -> dict:
    # Total rows per table, for the admin dashboard's headline numbers -- deliberately just counts,
    # not filtered by status/date, since get_stage_counts()/get_retention_info() already cover the
    # "how many are in what state" and "how far back does data go" angles.
    return {
        "raw_events": _execute("SELECT count(*)::int AS c FROM yard_stats.raw_events", fetch=True)[0]["c"],
        "visits": _execute("SELECT count(*)::int AS c FROM yard_stats.visits", fetch=True)[0]["c"],
        "sightings": _execute("SELECT count(*)::int AS c FROM yard_stats.sightings", fetch=True)[0]["c"],
        "visit_summaries": _execute("SELECT count(*)::int AS c FROM yard_stats.visit_summaries", fetch=True)[0]["c"],
    }


def get_stage_counts() -> dict:
    # Per-stage status breakdown (crop/video/ai on raw_events; video on visits) for the admin
    # dashboard's queue-health section -- table/column names below are always one of the fixed
    # literals passed by this function's own callers below, never caller-supplied, so building the
    # query with an f-string carries no injection risk.
    def _counts(table: str, column: str) -> dict:
        rows = _execute(
            f"SELECT {column} AS status, count(*)::int AS count FROM yard_stats.{table} "
            f"GROUP BY {column} ORDER BY {column}",
            fetch=True,
        )
        return {row["status"]: row["count"] for row in rows}

    return {
        "raw_events": {
            "crop_status": _counts("raw_events", "crop_status"),
            "video_status": _counts("raw_events", "video_status"),
            "ai_status": _counts("raw_events", "ai_status"),
        },
        "visits": {
            "video_status": _counts("visits", "video_status"),
            "summary_status": _counts("visits", "summary_status"),
        },
    }


def get_row_counts_by_object_type() -> dict:
    # Per-type row-count breakdown for the admin dashboard's "By object type" section -- raw_events
    # is grouped by its own single-label `objects` column; sightings by its own object_label.
    # Deliberately separate lists rather than one joined table -- a type can
    # have raw_events without a sighting yet (still queued/analyzing), so summing across tables
    # would either double- or under-count depending on how it's done; showing each table's own
    # breakdown side by side is unambiguous.
    return {
        "raw_events": _execute(
            "SELECT objects AS object_type, count(*)::int AS count FROM yard_stats.raw_events "
            "GROUP BY objects ORDER BY count DESC",
            fetch=True,
        ),
        "sightings": _execute(
            "SELECT object_label AS object_type, count(*)::int AS count FROM yard_stats.sightings "
            "GROUP BY object_label ORDER BY count DESC",
            fetch=True,
        ),
    }


def get_row_counts_by_camera() -> dict:
    # Same shape as get_row_counts_by_object_type, but grouped by camera instead of object type --
    # for the admin dashboard's "By camera" section, the natural companion view once video storage
    # (video.py's store_clip/store_visit_clip) and retention purge both went camera-aware.
    # raw_events has its own `camera` column directly; sightings doesn't (only object_label), so it
    # needs a join back to raw_events to attribute a camera.
    return {
        "raw_events": _execute(
            "SELECT camera, count(*)::int AS count FROM yard_stats.raw_events "
            "GROUP BY camera ORDER BY count DESC",
            fetch=True,
        ),
        "sightings": _execute(
            "SELECT re.camera AS camera, count(*)::int AS count FROM yard_stats.sightings s "
            "JOIN yard_stats.raw_events re ON re.id = s.raw_event_id "
            "GROUP BY re.camera ORDER BY count DESC",
            fetch=True,
        ),
    }


# How many rows per object type are actually measured when estimating that type's stored size.
# 25 was enough to land every type within 5% of the true figure on real production data (see
# _estimated_size_by_label), while keeping the whole call in the tens of milliseconds.
_DB_SIZE_SAMPLE_ROWS = 25


def _estimated_size_by_label(table: str, label_column: str, id_column: str = "id") -> list[dict]:
    # Estimates per-type stored bytes as (rows of that type) x (average row size, measured over a
    # small sample of that type's own newest rows).
    #
    # The obvious query -- sum(pg_column_size(t.*)) GROUP BY label -- is a trap on this schema.
    # Building the whole-row composite forces Postgres to DETOAST every row, and raw_events is
    # ~99.9% TOAST (measured in production: 1305 MB total, of which 1304 MB is out-of-line
    # crop_image_base64, against a 1.6 MB heap). So that query read and decompressed the entire
    # 1.3 GB table on every admin dashboard load -- 192k buffers touched, 165k of them read from
    # disk, ~3.0 s -- to produce a number this function's own callers only ever use for relative
    # "which type is using the most space" comparison. The planner gives no warning either: it
    # costed that scan at 277, because the detoast happens during projection where it can't see it.
    #
    # Sampling per type (not globally) matters: a global LIMIT sample missed `truck` entirely on
    # production and reported it as 0 bytes, which reads as "this type uses no space" rather than
    # "not sampled" -- worse than an approximation. The LATERAL join guarantees every type that has
    # any rows at all gets its own sample.
    #
    # Measured against the exact figures on production: car -4.9%, person -4.0%, truck -0.2%,
    # dog -0.00006%, ranking preserved -- at 46 ms and zero disk reads instead of 3.0 s and 1.3 GB.
    #
    # Still an approximation of true on-disk footprint for the same reasons as before (no tuple
    # header/alignment padding, no index space) -- get_db_size_info()'s pg_total_relation_size
    # figures remain the authoritative whole-table sizes.
    #
    # table/label_column/id_column are module-level literals at every call site below, never
    # caller-supplied, so interpolating them is not an injection surface (unlike requeue_failed's
    # caller-chosen table/stage, which is whitelist-validated via _REQUEUE_TARGETS).
    return _execute(
        f"""
        WITH per_type AS (
            SELECT {label_column} AS object_type, count(*)::bigint AS row_count
            FROM yard_stats.{table}
            GROUP BY {label_column}
        )
        SELECT p.object_type,
               (p.row_count * COALESCE(s.avg_bytes, 0))::bigint AS bytes,
               p.row_count,
               s.sampled_rows,
               true AS estimated
        FROM per_type p
        CROSS JOIN LATERAL (
            SELECT avg(pg_column_size(sample.*))::bigint AS avg_bytes,
                   count(*)::int AS sampled_rows
            FROM (
                SELECT * FROM yard_stats.{table} t
                -- IS NOT DISTINCT FROM, not = : a NULL label is a real group in per_type above
                -- (an unlabelled row still occupies space), and = would never match it.
                WHERE t.{label_column} IS NOT DISTINCT FROM p.object_type
                ORDER BY t.{id_column} DESC
                LIMIT {int(_DB_SIZE_SAMPLE_ROWS)}
            ) sample
        ) s
        ORDER BY bytes DESC
        """,
        fetch=True,
    )


def get_db_size_by_object_type() -> dict:
    # Per-type Postgres footprint, ESTIMATED from a per-type sample -- see _estimated_size_by_label
    # for why measuring it exactly is prohibitively expensive on this schema.
    return {
        "raw_events": _estimated_size_by_label("raw_events", "objects"),
        "sightings": _estimated_size_by_label("sightings", "object_label"),
    }


# (table, status_column, attempt_column, id_column) for every queue stage requeue_failed()
# supports -- the whitelist requeue_failed() validates against, so a caller-supplied stage/table
# name is never interpolated into SQL unchecked.
_REQUEUE_TARGETS = {
    ("raw_events", "crop"): ("yard_stats.raw_events", "crop_status", "crop_attempt_count", "crop_status_changed_at"),
    ("raw_events", "video"): ("yard_stats.raw_events", "video_status", "video_attempt_count", "video_status_changed_at"),
    ("raw_events", "ai"): ("yard_stats.raw_events", "ai_status", "ai_attempt_count", "ai_status_changed_at"),
    ("visits", "video"): ("yard_stats.visits", "video_status", "video_attempt_count", "video_status_changed_at"),
    ("visits", "summary"): ("yard_stats.visits", "summary_status", "summary_attempt_count", "summary_status_changed_at"),
}


def requeue_failed(table: str, stage: str) -> int:
    # The exact fix applied by hand via sql/queue-debug.sql's "retry every ai-failed item" query,
    # exposed as a real admin action instead of requiring direct psql access -- reset status back
    # to 'retry' with a fresh attempt count, so the next poll tick/claim picks it back up. table/
    # stage are validated against _REQUEUE_TARGETS before touching SQL, since they'd otherwise be
    # caller-supplied strings.
    target = _REQUEUE_TARGETS.get((table, stage))
    if target is None:
        raise ValueError(f"Unknown table/stage combination: {table}/{stage}")
    sql_table, status_col, attempt_col, changed_col = target
    rows = _execute(
        f"UPDATE {sql_table} SET {status_col} = 'retry', {attempt_col} = 0, {changed_col} = now() "
        f"WHERE {status_col} = 'failed' RETURNING 1",
        fetch=True,
    )
    return len(rows)


def skip_failed_older_than(table: str, stage: str, days: int) -> int:
    # requeue_failed's reset-to-retry assumes the failure was transient -- for a row that's a
    # genuinely permanent failure (corrupt/truncated media, a det_id Frigate no longer has, an
    # image the VLM can never parse), that just re-fails on the very next attempt and piles back
    # into the same 'failed' bucket, indistinguishable from a fresh, still-worth-retrying failure.
    # This is the other lever for that bucket: instead of retrying, mark anything that's been
    # sitting at 'failed' for at least `days` as 'skipped' -- the same terminal state a
    # has_snapshot=false row already gets (see mqtt_ingest.py) -- so it stops being retried or
    # counted as failed, without deleting the row itself. attempt_count is deliberately left as-is
    # (unlike requeue_failed's reset to 0) since it's no longer meaningful once terminal, and
    # keeping it is a small audit trail of how many attempts were made before giving up. Same
    # table/stage whitelist as requeue_failed -- these would otherwise be caller-supplied strings.
    target = _REQUEUE_TARGETS.get((table, stage))
    if target is None:
        raise ValueError(f"Unknown table/stage combination: {table}/{stage}")
    sql_table, status_col, _attempt_col, changed_col = target
    rows = _execute(
        f"UPDATE {sql_table} SET {status_col} = 'skipped', {changed_col} = now() "
        f"WHERE {status_col} = 'failed' AND {changed_col} < now() - make_interval(days => %s) "
        f"RETURNING 1",
        (days,),
        fetch=True,
    )
    return len(rows)


def get_db_size_info() -> dict:
    # Total DB size plus a per-table breakdown (yard_stats' own tables only) for the admin
    # dashboard's disk-usage section -- pg_total_relation_size includes indexes/TOAST, so this
    # matches what actually shows up in `docker exec ... du` on the Postgres data volume, not just
    # raw row bytes.
    total = _execute("SELECT pg_database_size(current_database())::bigint AS b", fetch=True)[0]["b"]
    tables = _execute(
        """
        SELECT relname AS table, pg_total_relation_size(c.oid)::bigint AS bytes
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'yard_stats' AND c.relkind = 'r'
        ORDER BY bytes DESC
        """,
        fetch=True,
    )
    return {"database_bytes": total, "tables": tables}


def get_vector_index_status() -> dict:
    # pgvector extension presence/version plus HNSW index health for the admin dashboard's vector
    # DB section -- indisvalid=false (e.g. after a killed concurrent build) is exactly the
    # condition the dashboard's "Reindex vector DB" button exists to fix.
    ext = _execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'", fetch=True)
    indexes = _execute(
        """
        SELECT indexrelid::regclass::text AS index, indisvalid, indisready
        FROM pg_index WHERE indexrelid::regclass::text IN (
            'yard_stats.idx_sightings_embedding', 'yard_stats.idx_visit_summaries_embedding'
        )
        """,
        fetch=True,
    )
    return {
        "extension_installed": bool(ext),
        "extension_version": ext[0]["extversion"] if ext else None,
        "embedding_dimensions": config.EMBEDDING_DIMENSIONS,
        "indexes": indexes,
    }


def reindex_vector_indexes() -> list[str]:
    # REINDEX rebuilds the HNSW index structure in place -- fixes an indisvalid=false index (e.g.
    # left behind by an interrupted build) and is the natural "tidy up" action after a large
    # /embeddings/backfill run, without the brief index-gap a DROP+CREATE would introduce.
    reindexed = []
    for index in ("idx_sightings_embedding", "idx_visit_summaries_embedding"):
        _execute(f"REINDEX INDEX yard_stats.{index}")
        reindexed.append(index)
    return reindexed


def get_retention_info() -> dict:
    # Lets a caller (the Q&A agent, via /status) tell "nothing happened in that range" apart from
    # "that range was already purged" -- config.RETENTION_MONTHS alone doesn't say how much data
    # actually survives right now (the scheduled sweep runs on its own slow cadence, so the true
    # oldest row can be somewhat newer than the nominal cutoff).
    rows = _execute(
        "SELECT min(start_ts) AS oldest_start_ts FROM yard_stats.raw_events", fetch=True,
    )
    return {
        "retention_months": config.RETENTION_MONTHS,
        "oldest_available_start_ts": rows[0]["oldest_start_ts"] if rows else None,
    }


def get_distinct_cameras() -> list[str]:
    # Backs the web UI's Camera filter dropdown -- queried directly from raw_events rather than
    # sourced from a config value (unlike OBJECT_TYPES, a manually-maintained env var) since
    # config.CAMERAS is an optional ingest-time allow-list that's usually unset (meaning "no
    # filter", not "here is the list of cameras") and would give an empty/stale dropdown on a
    # deployment that never set it, or silently miss a newly added camera until someone remembers
    # to update it. Querying real data instead means the dropdown always reflects reality.
    rows = _execute(
        "SELECT DISTINCT camera FROM yard_stats.raw_events WHERE camera IS NOT NULL ORDER BY camera",
        fetch=True,
    )
    return [row["camera"] for row in rows]


def count_sightings_missing_embedding() -> dict:
    # Dry-run counterpart for POST /embeddings/backfill, same shape as purge_older_than's own
    # always-count-first approach -- a sighting from before semantic search existed (or from any
    # run that didn't attach one) has embedding IS NULL, same condition
    # semantic_search_sightings already excludes on the read side. Covers both event-level
    # sightings and visit-level summaries.
    return {
        "sightings": _execute(
            "SELECT count(*)::int AS c FROM yard_stats.sightings WHERE embedding IS NULL",
            fetch=True,
        )[0]["c"],
        "visit_summaries": _execute(
            "SELECT count(*)::int AS c FROM yard_stats.visit_summaries WHERE embedding IS NULL",
            fetch=True,
        )[0]["c"],
    }


def get_sightings_missing_embedding(limit: int) -> list[dict]:
    # Oldest first (plain id order) -- a backfill has no "freshness" concept the way live queue
    # claims do (see claim_ai_batch's newest-first comment), so working through the backlog in a
    # stable, predictable order is simplest; repeated calls make steady progress either way.
    return _execute(
        """
        SELECT id, raw_event_id, object_label, description
        FROM yard_stats.sightings
        WHERE embedding IS NULL
        ORDER BY id
        LIMIT %s
        """,
        (limit,), fetch=True,
    )


def update_sighting_embedding(sighting_id: int, embedding: list[float]) -> None:
    _execute(
        "UPDATE yard_stats.sightings SET embedding = %s::vector WHERE id = %s",
        (_vector_literal(embedding), sighting_id),
    )


def get_raw_event(event_id: int) -> dict | None:
    rows = _execute(
        """
        SELECT *, (video_path IS NOT NULL) AS has_video,
               (image_path IS NOT NULL OR crop_image_base64 IS NOT NULL) AS has_image
        FROM yard_stats.raw_events WHERE id = %s
        """,
        (event_id,), fetch=True,
    )
    return rows[0] if rows else None


def get_raw_event_media(event_id: int) -> dict | None:
    # Just the three columns the media endpoints (GET /events/{id}/thumbnail, /image, and
    # /media/video/{id}) actually read, instead of get_raw_event's SELECT *.
    #
    # Worth its own function because of crop_image_base64: that column holds the full AI-facing
    # JPEG as base64 (~100-200KB at the default 1280px cap), and SELECT * pulls all of it over the
    # wire on every call. A web-UI grid page requests ~24 thumbnails at once, so the old path moved
    # several megabytes out of Postgres per page render purely to hand most of it straight to the
    # garbage collector -- the thumbnail endpoint only downscales it to 240px, and the video
    # endpoint never looks at it at all.
    #
    # The thumbnail/image endpoints still need crop_image_base64 itself (it IS the image source
    # when no file exists on disk), so this can't avoid fetching it in every case -- but it does
    # avoid fetching it for the video endpoint, and avoids dragging every other column along in all
    # three.
    rows = _execute(
        "SELECT image_path, crop_image_base64, video_path FROM yard_stats.raw_events WHERE id = %s",
        (event_id,), fetch=True,
    )
    return rows[0] if rows else None


def get_raw_event_video_path(event_id: int) -> str | None:
    # Narrower still -- GET /media/video/{id} only needs the path, never the image columns.
    rows = _execute(
        "SELECT video_path FROM yard_stats.raw_events WHERE id = %s",
        (event_id,), fetch=True,
    )
    return rows[0]["video_path"] if rows else None


def set_event_image_path(event_id: int, image_path: str) -> None:
    _execute(
        "UPDATE yard_stats.raw_events SET image_path = %s WHERE id = %s",
        (image_path, event_id),
    )


def get_sighting_for_event(raw_event_id: int) -> dict | None:
    # For GET /events/{id} -- surfaces the AI analysis result (object_label + description) in the
    # web UI's lightbox once ai_status='done'. At most one row ever exists per raw_event_id.
    rows = _execute(
        """
        SELECT s.id, s.raw_event_id, re.camera, re.zone, re.start_ts, s.object_label, s.description
        FROM yard_stats.sightings s
        JOIN yard_stats.raw_events re ON re.id = s.raw_event_id
        WHERE s.raw_event_id = %s
        """,
        (raw_event_id,), fetch=True,
    )
    return rows[0] if rows else None


def get_sightings_for_visit(visit_id: int) -> list[dict]:
    # Every sighting linked to this visit, not just the representative event's -- claim_ai_batch's
    # only_visit_representative now partitions by (visit_id, objects) rather than visit_id alone
    # (see there for why), so a visit can have more than one analyzed event: one representative per
    # distinct object type (a car and a person in the same visit each get their own sighting), not
    # just one per visit. Used by the web UI's visit lightbox to show all of them together instead
    # of only the single representative event's AI result GET /events/{id} would return. One flat
    # list now (not split by type -- there's no type split anywhere in this universal model).
    return _execute(
        """
        SELECT s.id, s.raw_event_id, re.camera, re.zone, re.start_ts, s.object_label, s.description
        FROM yard_stats.sightings s
        JOIN yard_stats.raw_events re ON re.id = s.raw_event_id
        WHERE re.visit_id = %s
        ORDER BY re.start_ts ASC
        """,
        (visit_id,), fetch=True,
    )


def insert_raw_event(event: dict, profile: dict | None = None) -> None:
    # video_status starts 'skipped' (not 'new') unless there's some reason to ever process this
    # event's own object type at all -- either storage is on (store_video_events) OR Telegram
    # wants a video for it even without storing one (send-without-store, see profile_config.py's
    # "send-to-Telegram-without-storing" section) -- a cheap flag set once at ingest, so the video
    # queue's WHERE video_status IN ('new','retry') never even considers these rows, rather than
    # special-casing a disabled feature inside the poll loop. Resolved via profile_config (type
    # override -> profiles.yaml `defaults:` -> config.py hardcoded fallback), not a bare
    # config.STORE_VIDEO_EVENTS read -- neither setting has an env var backing it at all any more
    # (see config.py), so reading a bare constant here would silently ignore a profiles.yaml
    # override/default.
    initial_video_status = "new" if profile_config.video_events_needed(profile, event["objects"]) else "skipped"
    # crop_status starts 'skipped' (not 'new') when has_snapshot is false -- Frigate can emit a
    # full "end" MQTT lifecycle for a tracked object it never actually saved a snapshot for (seen
    # in production: such det_ids 404 against Frigate's own /api/events/<id>), so cropping can
    # never succeed for these regardless of retries. Skipping at ingest keeps the row (accurate
    # yard-activity counts) without it piling up as an eternally-unprocessed 'new'.
    initial_crop_status = "new" if event["has_snapshot"] else "skipped"
    # ai_status gets the identical treatment, for the identical reason: claim_ai_batch hard-requires
    # crop_status='done' (an image is always guaranteed on every claimed row, never configurable),
    # so a row that can never get a crop can also never be claimed for AI analysis -- without this,
    # such a row would sit at ai_status='new' forever, indistinguishable from one genuinely waiting
    # on capacity (confirmed live: this was the majority of a reported ai_status='new' backlog).
    initial_ai_status = "new" if event["has_snapshot"] else "skipped"
    _execute(
        """
        INSERT INTO yard_stats.raw_events
            (camera, zone, objects, start_ts, end_ts, det_id, has_clip, has_snapshot,
             crop_status, video_status, ai_status)
        VALUES (%s, %s, %s, to_timestamp(%s), to_timestamp(%s), %s, %s, %s, %s, %s, %s)
        """,
        (
            event["camera"], event["zone"], event["objects"],
            event["start_time"], event["end_time"], event["det_id"],
            event["has_clip"], event["has_snapshot"], initial_crop_status, initial_video_status,
            initial_ai_status,
        ),
    )


def get_visit(visit_id: int) -> dict | None:
    # Mirrors get_raw_event -- used by GET /media/video/visit/{id} to serve a visit's own stored
    # clip (STORE_VIDEO_ALERTS), a completely separate video/storage location from any raw_event's.
    rows = _execute(
        "SELECT *, (video_path IS NOT NULL) AS has_video FROM yard_stats.visits WHERE id = %s",
        (visit_id,), fetch=True,
    )
    return rows[0] if rows else None


def _get_representative_object_label_for_det_ids(det_ids: list) -> str | None:
    # Same "earliest linked raw_event" representative definition as get_representative_event_for_
    # visit, but matched by det_id instead of visit_id -- used by record_visit, which needs this
    # *before* the visit row (and its raw_events.visit_id link) exists yet.
    if not det_ids:
        return None
    rows = _execute(
        """
        SELECT objects FROM yard_stats.raw_events
        WHERE det_id = ANY(%s)
        ORDER BY start_ts ASC, id ASC
        LIMIT 1
        """,
        (det_ids,), fetch=True,
    )
    return rows[0]["objects"] if rows else None


def record_visit(review: dict, profile: dict | None = None) -> int | None:
    # Populates the previously-unwired visits table / raw_events.visit_id+reconciled from
    # Frigate's own review/alert grouping (frigate/reviews MQTT topic) -- one review segment
    # already bundles the det_ids Frigate's tracker considers the same real-world activity
    # (occlusion/re-ID, label flicker e.g. car -> truck mid-track), so this reuses that grouping
    # instead of reimplementing a merge heuristic ourselves. Grouping is per-camera only --
    # confirmed live against production Frigate that a review's "camera" is a single value, never
    # a list -- so cameras/camera_count are set for just that one camera; a cross-camera merge on
    # top of this (same zone, overlapping time window, different camera) is a separate, not-yet-
    # built layer. Insert + link in one transaction, same pattern as complete_sighting.
    #
    # store_video_alerts is resolved against the visit's own representative object type (same
    # single-type-per-visit convention claim_visit_video_batch already uses for a visit that can
    # span multiple distinct types) -- computed here via det_ids since the visit row (and its
    # raw_events.visit_id link, which get_representative_event_for_visit relies on) doesn't exist
    # yet at this point.
    representative_label = _get_representative_object_label_for_det_ids(review["det_ids"])
    # video_status starts 'skipped' (not 'new') unless storage OR Telegram-video-without-storage
    # wants this visit's representative type processed at all -- same reasoning as
    # insert_raw_event's initial_video_status: a cheap flag set once at insert, so the visit video
    # queue's WHERE clause never even considers these rows while neither is wanted.
    initial_video_status = "new" if profile_config.video_alerts_needed(profile, representative_label) else "skipped"
    # Own pooled connection for the whole transaction -- no other thread can see or touch it, so
    # the autocommit flip that used to need a global lock is now inherently thread-safe.
    with _checkout_connection(autocommit=False) as conn:
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    """
                    INSERT INTO yard_stats.visits
                        (zone, objects, start_ts, end_ts, cameras, camera_count, video_status, thumb_time)
                    VALUES (%s, %s, to_timestamp(%s), to_timestamp(%s), %s, 1, %s, %s)
                    RETURNING id
                    """,
                    (review["zone"], review["objects"], review["start_time"], review["end_time"],
                     review["camera"], initial_video_status, review.get("thumb_time")),
                )
                visit_id = cur.fetchone()["id"]
                if review["det_ids"]:
                    cur.execute(
                        """
                        UPDATE yard_stats.raw_events
                        SET visit_id = %s, reconciled = true
                        WHERE det_id = ANY(%s)
                        """,
                        (visit_id, review["det_ids"]),
                    )
            conn.commit()
            return visit_id
        except Exception:
            conn.rollback()
            raise


def get_representative_event_for_visit(visit_id: int) -> dict | None:
    # The visit's earliest-linked raw_event (same "representative" definition as list_visits) --
    # used right after record_visit to grab a crop image for the Telegram visit-summary
    # notification, if one's already available (the crop stage may not have finished by the time
    # the review closes -- see telegram.send_visit_summary).
    rows = _execute(
        """
        SELECT id, camera, objects, crop_image_base64, image_path, det_id
        FROM yard_stats.raw_events
        WHERE visit_id = %s
        ORDER BY start_ts ASC, id ASC
        LIMIT 1
        """,
        (visit_id,), fetch=True,
    )
    return rows[0] if rows else None


def set_visit_telegram_photo_message_id(visit_id: int, message_id: int) -> None:
    _execute(
        "UPDATE yard_stats.visits SET telegram_photo_message_id = %s WHERE id = %s",
        (message_id, visit_id),
    )


def count_events_for_visit(visit_id: int) -> int:
    rows = _execute(
        "SELECT count(*)::int AS c FROM yard_stats.raw_events WHERE visit_id = %s",
        (visit_id,), fetch=True,
    )
    return rows[0]["c"] if rows else 0


def _video_ready_clause(
    status_col: str,
    changed_at_col: str,
    new_anchor_sql: str,
    initial_wait_seconds: float | None,
    retry_wait_seconds: float | None,
    post_padding_seconds: float,
) -> tuple[str, list]:
    # Shared by claim_video_batch/claim_visit_video_batch -- see either one's comment.
    # new_anchor_sql contains exactly one %s (the post-padding seconds).
    if initial_wait_seconds is None:
        initial_wait_seconds = config.VIDEO_INITIAL_WAIT_SECONDS
    if retry_wait_seconds is None:
        retry_wait_seconds = config.VIDEO_RETRY_WAIT_SECONDS
    clause = f"""
        AND (
            ({status_col} = 'new' AND {new_anchor_sql} <= now() - (%s * interval '1 second'))
            OR ({status_col} = 'retry' AND {changed_at_col} <= now() - (%s * interval '1 second'))
        )
    """
    return clause, [max(0.0, float(post_padding_seconds or 0)), initial_wait_seconds, retry_wait_seconds]


def reap_stale_visit_video_processing() -> None:
    _execute(
        """
        UPDATE yard_stats.visits
        SET video_status = 'retry', video_status_changed_at = now()
        WHERE video_status = 'processing'
          AND video_status_changed_at < now() - (%s * interval '1 minute')
        """,
        (config.STALE_MINUTES,),
    )


def count_visit_video_in_progress() -> int:
    rows = _execute(
        "SELECT count(*)::int AS c FROM yard_stats.visits WHERE video_status = 'processing'",
        fetch=True,
    )
    return rows[0]["c"] if rows else 0


def claim_visit_video_batch(
    limit: int,
    max_age_hours: float | None = None,
    object_types: list[str] | None = None,
    exclude_object_types: list[str] | None = None,
    initial_wait_seconds: float | None = None,
    retry_wait_seconds: float | None = None,
    post_padding_seconds: float = 0,
) -> list:
    # Mirrors claim_video_batch exactly (CTE form for the same FOR UPDATE SKIP LOCKED reason, and
    # the same newest-first + max_age_hours safety valve), just against visits instead of
    # raw_events -- one clip per visit's whole start_ts->end_ts span, independent of any per-event
    # video. See alert_video_worker.py.
    #
    # object_types/exclude_object_types match against the visit's own *representative* event's
    # objects (via a LATERAL join) rather than visits.objects, since a visit's objects column can
    # span more than one distinct type (e.g. "car,person") and there's no single-type-safe way to
    # filter the row itself by one label. Only joined in at all when a filter is actually requested,
    # so the unfiltered default case (both None) runs the exact same query as before per-type
    # overrides existed.
    #
    # initial_wait_seconds / retry_wait_seconds / post_padding_seconds -- readiness gates enforced
    # at claim time instead of by sleeping inside the (single-threaded) worker after the claim,
    # which used to idle once PER ROW (a batch of N fresh rows waited N x VIDEO_INITIAL_WAIT_SECONDS,
    # and every failure slept VIDEO_RETRY_WAIT_SECONDS before the next row was even looked at).
    # A not-yet-ready row simply stays 'new'/'retry' until a later poll tick. A 'new' row waits
    # until initial_wait_seconds have passed since BOTH the visit row's own creation (the review closing) and end_ts + post_padding_seconds
    # (the clip's own requested tail -- Frigate can't serve footage it hasn't recorded yet, which
    # matters once video_post_padding_seconds is raised). A 'retry' row waits retry_wait_seconds
    # since its last failure (video_status_changed_at).
    ready_clause, ready_params = _video_ready_clause(
        "v.video_status", "v.video_status_changed_at",
        "GREATEST(v.created_at, v.end_ts + (%s * interval '1 second'))",
        initial_wait_seconds, retry_wait_seconds, post_padding_seconds,
    )
    age_clause = ""
    type_clause = ""
    join_clause = ""
    params: list = list(ready_params)
    if object_types is not None or exclude_object_types is not None:
        join_clause = """
            JOIN LATERAL (
                SELECT re.objects FROM yard_stats.raw_events re
                WHERE re.visit_id = v.id
                ORDER BY re.start_ts ASC, re.id ASC
                LIMIT 1
            ) rep ON true
        """
        if object_types is not None:
            type_clause = "AND rep.objects = ANY(%s)"
            params.append(object_types)
        else:
            type_clause = "AND NOT (rep.objects = ANY(%s))"
            params.append(exclude_object_types)
    if max_age_hours is not None:
        age_clause = "AND v.start_ts >= now() - (%s * interval '1 hour')"
        params.append(max_age_hours)
    params.append(limit)
    return _execute(
        f"""
        WITH claimable AS (
            SELECT v.id FROM yard_stats.visits v
            {join_clause}
            WHERE v.video_status IN ('new', 'retry')
            {ready_clause}
            {type_clause}
            {age_clause}
            ORDER BY v.start_ts DESC
            LIMIT %s
            FOR UPDATE SKIP LOCKED
        )
        UPDATE yard_stats.visits
        SET video_status = 'processing', video_status_changed_at = now()
        FROM claimable
        WHERE yard_stats.visits.id = claimable.id
        RETURNING yard_stats.visits.*
        """,
        params,
        fetch=True,
    )


def mark_visit_video_done(visit_id: int, video_path: str | None) -> None:
    # video_path is None for a visit sent to Telegram without being stored (send-without-store,
    # see profile_config.py) -- video_status still ends up 'done' (the work completed
    # successfully), just with nothing left to serve back from our own system afterward.
    _execute(
        """
        UPDATE yard_stats.visits
        SET video_status = 'done', video_status_changed_at = now(), video_path = %s
        WHERE id = %s
        """,
        (video_path, visit_id),
    )


def mark_visit_video_retry_or_failed(visit_id: int, max_attempts: int) -> None:
    _execute(
        """
        UPDATE yard_stats.visits
        SET video_attempt_count = video_attempt_count + 1,
            video_status = CASE WHEN video_attempt_count + 1 >= %s THEN 'failed' ELSE 'retry' END,
            video_status_changed_at = now()
        WHERE id = %s
        """,
        (max_attempts, visit_id),
    )


def release_visit_video_claim(visit_id: int) -> None:
    # Same as release_crop_claim, for the visits video stage.
    _execute(
        """
        UPDATE yard_stats.visits
        SET video_status = 'retry', video_status_changed_at = now()
        WHERE id = %s
        """,
        (visit_id,),
    )


def reap_stale_visit_summary_processing(stale_minutes: int) -> None:
    _execute(
        """
        UPDATE yard_stats.visits
        SET summary_status = 'retry', summary_status_changed_at = now()
        WHERE summary_status = 'processing'
          AND summary_status_changed_at < now() - (%s * interval '1 minute')
        """,
        (stale_minutes,),
    )


def count_visit_summary_in_progress() -> int:
    rows = _execute(
        "SELECT count(*)::int AS c FROM yard_stats.visits WHERE summary_status = 'processing'",
        fetch=True,
    )
    return rows[0]["c"] if rows else 0


def claim_visit_summary_batch(
    parallel_limit: int, stale_minutes: int, max_age_hours: float | None = None,
) -> list:
    # Same reap-stale + count-in-progress + CTE-`FOR UPDATE SKIP LOCKED` shape every other claim
    # function here uses, newest-start_ts-first. Eligibility is the one thing genuinely different
    # from every other claim function: a visit is only claimable once the events stage has
    # genuinely finished (one way or another) with *every* raw_event it grouped -- at least one
    # linked event exists, and none of them still has a non-terminal ai_status ('new'/'processing'/
    # 'retry'). This mirrors the existing crop-stage -> video/AI-stage "only claim what the
    # upstream stage already finished" relationship, just one level further downstream.
    reap_stale_visit_summary_processing(stale_minutes)
    in_progress = count_visit_summary_in_progress()
    capacity = max(0, parallel_limit - in_progress)
    if capacity == 0:
        return []

    age_clause = ""
    params: list = []
    if max_age_hours is not None:
        age_clause = "AND v.start_ts >= now() - (%s * interval '1 hour')"
        params.append(max_age_hours)
    params.append(capacity)

    return _execute(
        f"""
        WITH claimable AS (
            SELECT v.id FROM yard_stats.visits v
            WHERE v.summary_status IN ('new', 'retry')
              AND EXISTS (SELECT 1 FROM yard_stats.raw_events re WHERE re.visit_id = v.id)
              AND NOT EXISTS (
                  SELECT 1 FROM yard_stats.raw_events re
                  WHERE re.visit_id = v.id AND re.ai_status NOT IN ('done', 'skipped', 'failed')
              )
              {age_clause}
            ORDER BY v.start_ts DESC
            LIMIT %s
            FOR UPDATE SKIP LOCKED
        )
        UPDATE yard_stats.visits
        SET summary_status = 'processing', summary_status_changed_at = now()
        FROM claimable
        WHERE yard_stats.visits.id = claimable.id
        RETURNING yard_stats.visits.*
        """,
        params,
        fetch=True,
    )


def mark_visit_summary_skipped(visit_id: int) -> None:
    # A visit whose linked events produced no sighting text at all to summarize (e.g. every one
    # ended up ai_status='skipped'/'failed' with no real sighting row) -- terminal, same "nothing
    # to do here, ever" treatment a has_snapshot=false row already gets at ingest time.
    _execute(
        "UPDATE yard_stats.visits SET summary_status = 'skipped', summary_status_changed_at = now() WHERE id = %s",
        (visit_id,),
    )


def fail_visit_summary(visit_id: int, max_attempts: int) -> dict:
    # Same retry-or-fail-with-cap CASE logic as fail_ai_event, against visits.summary_status.
    rows = _execute(
        """
        UPDATE yard_stats.visits
        SET summary_attempt_count = summary_attempt_count + 1,
            summary_status = CASE WHEN summary_attempt_count + 1 >= %s THEN 'failed' ELSE 'retry' END,
            summary_status_changed_at = now()
        WHERE id = %s
        RETURNING summary_status, summary_attempt_count
        """,
        (max_attempts, visit_id),
        fetch=True,
    )
    return rows[0]


def complete_visit_summary(visit_id: int, summary: str | None, embedding: list[float] | None = None) -> int:
    # Same insert-plus-mark-done-in-one-transaction shape as complete_sighting, just against
    # visit_summaries/visits.summary_status instead of sightings/raw_events.ai_status.
    # Own pooled connection for the whole transaction -- see record_visit's note.
    with _checkout_connection(autocommit=False) as conn:
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    """
                    INSERT INTO yard_stats.visit_summaries (visit_id, summary, embedding)
                    VALUES (%s, %s, %s::vector)
                    RETURNING id
                    """,
                    (visit_id, summary, _vector_literal(embedding)),
                )
                summary_id = cur.fetchone()["id"]
                cur.execute(
                    "UPDATE yard_stats.visits SET summary_status = 'done', summary_status_changed_at = now() WHERE id = %s",
                    (visit_id,),
                )
            conn.commit()
            return summary_id
        except Exception:
            conn.rollback()
            raise


def get_visit_summary(visit_id: int) -> dict | None:
    # The visit's own summary (visit_summary_worker.py), if that stage has produced one -- used by
    # GET /visits/{id}/sightings so the web UI's lightbox can show it alongside the per-event
    # sightings list. Null until the stage is enabled, hasn't finished yet, or was skipped.
    rows = _execute(
        """
        SELECT id, visit_id, summary
        FROM yard_stats.visit_summaries WHERE visit_id = %s
        ORDER BY id DESC LIMIT 1
        """,
        (visit_id,), fetch=True,
    )
    return rows[0] if rows else None


def get_visit_summaries_missing_embedding(limit: int) -> list[dict]:
    return _execute(
        "SELECT id, visit_id, summary FROM yard_stats.visit_summaries WHERE embedding IS NULL ORDER BY id LIMIT %s",
        (limit,), fetch=True,
    )


def update_visit_summary_embedding(summary_id: int, embedding: list[float]) -> None:
    _execute(
        "UPDATE yard_stats.visit_summaries SET embedding = %s::vector WHERE id = %s",
        (_vector_literal(embedding), summary_id),
    )


def reap_stale_processing() -> None:
    # Mirrors the n8n processors' "Reap Stale Processing Items" node, scoped to crop_status
    # instead of the (now n8n-only) ai_status.
    _execute(
        """
        UPDATE yard_stats.raw_events
        SET crop_status = 'retry', crop_status_changed_at = now()
        WHERE crop_status = 'processing'
          AND crop_status_changed_at < now() - (%s * interval '1 minute')
        """,
        (config.STALE_MINUTES,),
    )


def count_in_progress() -> int:
    rows = _execute(
        "SELECT count(*)::int AS in_progress_count FROM yard_stats.raw_events WHERE crop_status = 'processing'",
        fetch=True,
    )
    return rows[0]["in_progress_count"] if rows else 0


def claim_next_batch(limit: int, initial_wait_seconds: float | None = None) -> list:
    # FOR UPDATE SKIP LOCKED -- same atomic multi-row claim pattern as n8n's "Claim Next Batch"
    # node, just running in one process instead of possibly-overlapping n8n executions. Ingests
    # every Frigate label (car, truck, person, dog, ...), not just car/person.
    #
    # ORDER BY created_at DESC (not ASC) -- newest-eligible-first, same deliberate priority
    # inversion as claim_ai_batch/claim_video_batch: when a backlog outnumbers available capacity,
    # the most recent rows win and older ones keep waiting, only getting swept up once the backlog
    # drops below capacity. Crop is the very first stage -- everything downstream (video, AI) can
    # only ever become eligible after crop_status='done', so an oldest-first crop queue means fresh
    # events wait behind however large the backlog is before they're even croppable at all. This
    # was flipped after confirming in production the crop backlog was tens of thousands of rows
    # deep and growing faster than PARALLEL_LIMIT could clear it oldest-first.
    #
    # CTE, not a plain `WHERE id IN (SELECT ... LIMIT %s FOR UPDATE SKIP LOCKED)` subquery --
    # confirmed in practice that the subquery form does NOT reliably cap the UPDATE at `limit`
    # rows when the subquery self-references the same table being updated (reproduced: 3 eligible
    # rows, LIMIT 2, claimed all 3). The CTE forms an optimization fence so the claimable-id set is
    # computed exactly once and the outer UPDATE only ever touches those rows.
    #
    # initial_wait_seconds -- a 'new' row only becomes claimable once it's at least this old
    # (CROP_INITIAL_WAIT_SECONDS: Frigate is still finalizing the event's snapshot right after the
    # "end" message). Enforced here at claim time rather than by sleeping in crop_worker after the
    # claim -- the old in-thread sleep ran once PER ROW, so a batch of N fresh rows idled N x the
    # wait before the last one was even attempted. Not-yet-ready rows now just stay 'new' until a
    # later poll tick. 'retry' rows were never delayed and still aren't.
    if initial_wait_seconds is None:
        initial_wait_seconds = config.CROP_INITIAL_WAIT_SECONDS
    return _execute(
        """
        WITH claimable AS (
            SELECT id FROM yard_stats.raw_events
            WHERE has_snapshot = true AND crop_status IN ('new', 'retry')
              AND (crop_status = 'retry' OR created_at <= now() - (%s * interval '1 second'))
            ORDER BY created_at DESC
            LIMIT %s
            FOR UPDATE SKIP LOCKED
        )
        UPDATE yard_stats.raw_events
        SET crop_status = 'processing', crop_status_changed_at = now()
        FROM claimable
        WHERE yard_stats.raw_events.id = claimable.id
        RETURNING yard_stats.raw_events.*
        """,
        (initial_wait_seconds, limit),
        fetch=True,
    )


def mark_crop_done(event_id: int, crop_image_base64: str, sub_label: str | None, score: float | None) -> None:
    _execute(
        """
        UPDATE yard_stats.raw_events
        SET crop_status = 'done', crop_status_changed_at = now(),
            crop_image_base64 = %s, sub_label = %s, score = %s
        WHERE id = %s
        """,
        (crop_image_base64, sub_label, score, event_id),
    )


def mark_crop_failed(event_id: int, max_attempts: int | None = None) -> None:
    # Same retry-or-fail-with-cap logic as n8n's "Handle Failure (Retry or Fail)" node.
    # max_attempts is a parameter for consistency with every sibling
    # (mark_video_retry_or_failed/mark_visit_video_retry_or_failed/fail_ai_event/
    # fail_visit_summary), which all take theirs from the caller. Defaults to config.MAX_ATTEMPTS
    # when omitted, so the existing crop_worker call site keeps working unchanged.
    _execute(
        """
        UPDATE yard_stats.raw_events
        SET crop_attempt_count = crop_attempt_count + 1,
            crop_status = CASE WHEN crop_attempt_count + 1 >= %s THEN 'failed' ELSE 'retry' END,
            crop_status_changed_at = now()
        WHERE id = %s
        """,
        (config.MAX_ATTEMPTS if max_attempts is None else max_attempts, event_id),
    )


def release_crop_claim(event_id: int) -> None:
    # Frigate was down (frigate_health.confirm_down) when this row's request failed: put it back to
    # 'retry' WITHOUT counting an attempt, so an outage delays rows instead of failing them. The
    # health gate keeps it from being re-claimed until Frigate answers again.
    _execute(
        """
        UPDATE yard_stats.raw_events
        SET crop_status = 'retry', crop_status_changed_at = now()
        WHERE id = %s
        """,
        (event_id,),
    )


def set_telegram_photo_message_id(event_id: int, message_id: int) -> None:
    _execute(
        "UPDATE yard_stats.raw_events SET telegram_photo_message_id = %s WHERE id = %s",
        (message_id, event_id),
    )


def reap_stale_video_processing() -> None:
    _execute(
        """
        UPDATE yard_stats.raw_events
        SET video_status = 'retry', video_status_changed_at = now()
        WHERE video_status = 'processing'
          AND video_status_changed_at < now() - (%s * interval '1 minute')
        """,
        (config.STALE_MINUTES,),
    )


def count_video_in_progress() -> int:
    rows = _execute(
        "SELECT count(*)::int AS in_progress_count FROM yard_stats.raw_events WHERE video_status = 'processing'",
        fetch=True,
    )
    return rows[0]["in_progress_count"] if rows else 0


def claim_video_batch(
    limit: int,
    max_age_hours: float | None = None,
    object_types: list[str] | None = None,
    exclude_object_types: list[str] | None = None,
    initial_wait_seconds: float | None = None,
    retry_wait_seconds: float | None = None,
    post_padding_seconds: float = 0,
) -> list:
    # Only claims rows the crop stage has already finished with -- video download uses the same
    # camera/start/end window regardless of crop_status, but there's no reason to spend download
    # bandwidth on a row that might still fail crop-stage validation upstream, and this keeps the
    # video stage a strict downstream consumer of the crop stage, same relationship the AI stage
    # already has with crop_status='done'.
    #
    # ORDER BY created_at DESC (not ASC) -- newest-eligible-first, same reasoning as
    # claim_next_batch/claim_ai_batch: under a backlog, keeps the video stage caught up on fresh
    # events instead of working through however old a backlog has piled up first. Pairs with
    # max_age_hours below for backlog that's too old to bother with at all.
    #
    # CTE, not a plain `WHERE id IN (SELECT ... LIMIT %s FOR UPDATE SKIP LOCKED)` subquery -- see
    # claim_next_batch's comment for why (confirmed the subquery form over-claims past `limit`).
    #
    # max_age_hours -- same throughput safety valve as claim_ai_batch's: past this cutoff, a row
    # just stays video_status='new'/'retry' indefinitely rather than spending an attempt on a clip
    # that's very likely already rolled off Frigate's continuous-recording buffer.
    #
    # object_types/exclude_object_types -- an include-or-exclude pair (at most one set, see
    # profile_config.video_events_claim_filter), not a plain include-list against every known
    # label: STORE_VIDEO_EVENTS applies to any Frigate label by default, and OBJECT_TYPES is
    # otherwise a cosmetic list (just the web UI's Type dropdown source) -- an include-only filter
    # against it would silently stop storing video for any real label that isn't in that list.
    # Both None (the default) means no per-type filtering at all, identical to this function's
    # behavior before
    # per-type overrides existed.
    #
    # initial_wait_seconds / retry_wait_seconds / post_padding_seconds -- readiness gates enforced
    # at claim time instead of by sleeping inside the (single-threaded) worker after the claim,
    # which used to idle once PER ROW (a batch of N fresh rows waited N x VIDEO_INITIAL_WAIT_SECONDS,
    # and every failure slept VIDEO_RETRY_WAIT_SECONDS before the next row was even looked at).
    # A not-yet-ready row simply stays 'new'/'retry' until a later poll tick. A 'new' row waits
    # until initial_wait_seconds have passed since BOTH crop completion (crop_status_changed_at) and end_ts + post_padding_seconds
    # (the clip's own requested tail -- Frigate can't serve footage it hasn't recorded yet, which
    # matters once video_post_padding_seconds is raised). A 'retry' row waits retry_wait_seconds
    # since its last failure (video_status_changed_at).
    ready_clause, ready_params = _video_ready_clause(
        "video_status", "video_status_changed_at",
        "GREATEST(crop_status_changed_at, end_ts + (%s * interval '1 second'))",
        initial_wait_seconds, retry_wait_seconds, post_padding_seconds,
    )
    age_clause = ""
    type_clause = ""
    params: list = list(ready_params)
    if object_types is not None:
        type_clause = "AND objects = ANY(%s)"
        params.append(object_types)
    elif exclude_object_types is not None:
        type_clause = "AND NOT (objects = ANY(%s))"
        params.append(exclude_object_types)
    if max_age_hours is not None:
        age_clause = "AND created_at >= now() - (%s * interval '1 hour')"
        params.append(max_age_hours)
    params.append(limit)
    return _execute(
        f"""
        WITH claimable AS (
            SELECT id FROM yard_stats.raw_events
            WHERE crop_status = 'done' AND video_status IN ('new', 'retry')
            {ready_clause}
            {type_clause}
            {age_clause}
            ORDER BY created_at DESC
            LIMIT %s
            FOR UPDATE SKIP LOCKED
        )
        UPDATE yard_stats.raw_events
        SET video_status = 'processing', video_status_changed_at = now()
        FROM claimable
        WHERE yard_stats.raw_events.id = claimable.id
        RETURNING yard_stats.raw_events.*
        """,
        params,
        fetch=True,
    )


def mark_video_done(event_id: int, video_path: str | None) -> None:
    # video_path is None for an event sent to Telegram without being stored (send-without-store,
    # see profile_config.py) -- video_status still ends up 'done' (the work completed
    # successfully), just with nothing left to serve back from our own system afterward.
    _execute(
        """
        UPDATE yard_stats.raw_events
        SET video_status = 'done', video_status_changed_at = now(), video_path = %s
        WHERE id = %s
        """,
        (video_path, event_id),
    )


def mark_video_retry_or_failed(event_id: int, max_attempts: int) -> None:
    # Same retry-or-fail-with-cap CASE logic as mark_crop_failed/fail_ai_event.
    _execute(
        """
        UPDATE yard_stats.raw_events
        SET video_attempt_count = video_attempt_count + 1,
            video_status = CASE WHEN video_attempt_count + 1 >= %s THEN 'failed' ELSE 'retry' END,
            video_status_changed_at = now()
        WHERE id = %s
        """,
        (max_attempts, event_id),
    )


def release_video_claim(event_id: int) -> None:
    # Same as release_crop_claim, for the events video stage.
    _execute(
        """
        UPDATE yard_stats.raw_events
        SET video_status = 'retry', video_status_changed_at = now()
        WHERE id = %s
        """,
        (event_id,),
    )


def _delete_video_files(paths: list[str]) -> int:
    # Filesystem side-effect, deliberately run outside any DB transaction -- a delete here can't
    # be rolled back, so it happens after the caller already knows which rows/paths matched, not
    # nested inside the DELETE statements themselves. Missing files (already deleted, or a path
    # from before VIDEO_STORAGE_PATH was ever configured) are not treated as errors.
    deleted = 0
    for path in paths:
        if not path:
            continue
        try:
            os.remove(path)
            deleted += 1
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("Failed to delete video file %s during retention cleanup", path, exc_info=True)
    return deleted


def run_retention_cleanup(retention_months: int) -> None:
    # Same FK-safe child-before-parent delete order as the (now superseded) n8n
    # "retention-cleanup.json" workflow -- video files are collected and removed first (their
    # paths only exist on the raw_events rows about to be deleted), then the usual DB sweep runs.
    # visits can now also have a video_path (see alert_video_worker.py) -- collected the same way,
    # otherwise a visit-level clip would be orphaned on disk once its DB row is deleted below.
    video_paths = [
        row["video_path"] for row in _execute(
            """
            SELECT video_path FROM yard_stats.raw_events
            WHERE start_ts < now() - (%s || ' months')::interval AND video_path IS NOT NULL
            """,
            (retention_months,), fetch=True,
        )
    ]
    video_paths += [
        row["video_path"] for row in _execute(
            """
            SELECT video_path FROM yard_stats.visits
            WHERE start_ts < now() - (%s || ' months')::interval AND video_path IS NOT NULL
            """,
            (retention_months,), fetch=True,
        )
    ]
    # raw_events.image_path (STORE_EVENT_IMAGES) -- the events stage's own full-resolution crop,
    # collected the same way as video_path above.
    video_paths += [
        row["image_path"] for row in _execute(
            """
            SELECT image_path FROM yard_stats.raw_events
            WHERE start_ts < now() - (%s || ' months')::interval AND image_path IS NOT NULL
            """,
            (retention_months,), fetch=True,
        )
    ]
    deleted_files = _delete_video_files(video_paths)

    _execute(
        """
        DELETE FROM yard_stats.sightings WHERE raw_event_id IN (
            SELECT id FROM yard_stats.raw_events WHERE start_ts < now() - (%s || ' months')::interval
        )
        """,
        (retention_months,),
    )
    # visit_summaries references visits(id) with no ON DELETE CASCADE -- must go before the visits
    # DELETE below, same child-before-parent reasoning as sightings above
    # (raw_event_id -> raw_events(id)).
    _execute(
        """
        DELETE FROM yard_stats.visit_summaries WHERE visit_id IN (
            SELECT id FROM yard_stats.visits WHERE start_ts < now() - (%s || ' months')::interval
        )
        """,
        (retention_months,),
    )
    # raw_events.visit_id references visits(id) -- the opposite direction from the delete order
    # below (visits before raw_events), so a visit about to be deleted can't still have a
    # raw_event pointing at it, deleted or not (a visit's start_ts is set from its earliest-linked
    # event, but a long-lived visit -- e.g. a car parked for 20+ minutes -- can have later-linked
    # events that individually aren't old enough to be purged in this same pass). Decoupling first
    # makes the delete order below safe regardless of that edge case, rather than relying on every
    # linked raw_event always being at least as old as its visit.
    _execute(
        """
        UPDATE yard_stats.raw_events SET visit_id = NULL WHERE visit_id IN (
            SELECT id FROM yard_stats.visits WHERE start_ts < now() - (%s || ' months')::interval
        )
        """,
        (retention_months,),
    )
    _execute(
        "DELETE FROM yard_stats.visits WHERE start_ts < now() - (%s || ' months')::interval",
        (retention_months,),
    )
    _execute(
        "DELETE FROM yard_stats.raw_events WHERE start_ts < now() - (%s || ' months')::interval",
        (retention_months,),
    )
    # Scheduled-report history and hourly digests (both summarize the same sightings) follow the
    # same policy.
    _execute(
        "DELETE FROM yard_stats.scheduled_reports WHERE window_end < now() - (%s || ' months')::interval",
        (retention_months,),
    )
    _execute(
        "DELETE FROM yard_stats.hourly_summaries WHERE hour_start < now() - (%s || ' months')::interval",
        (retention_months,),
    )
    logger.info(
        "Retention cleanup applied (retention_months=%s, video_files_deleted=%s)",
        retention_months, deleted_files,
    )


def purge_older_than(
    cutoff: datetime, execute: bool, object_label: str | None = None, camera: str | None = None,
) -> dict:
    # Ad-hoc counterpart to run_retention_cleanup above -- same FK-safe child-before-parent
    # delete order, but keyed on a caller-supplied cutoff timestamp instead of the fixed
    # config.RETENTION_MONTHS, and always counts first so a dry run (execute=False) and a real
    # run report the identical shape of result.
    #
    # object_label (optional) scopes this purge to a single Frigate object type -- deliberately
    # raw_events/sightings only. visits/visit_summaries are never touched when object_label is set:
    # a visit can span multiple distinct object types (see "Visit grouping" in CLAUDE.md), so there
    # is no single-type-safe way to decide whether the visit *row itself* belongs to just one
    # type's purge -- only the type-scoped raw_events/sightings have an
    # unambiguous single label to filter on. Purging "all types" (object_label=None) still covers
    # visits/visit_summaries exactly as before this param existed.
    #
    # camera (optional) scopes to a single Frigate camera -- unlike object_label, this DOES apply
    # to visits/visit_summaries too: visit grouping is per-camera only (see "Visit grouping" in
    # CLAUDE.md), so a visit's own `cameras` column is always a single, unambiguous value, with none
    # of object_label's multi-type-per-visit ambiguity.
    type_clause = "AND re.objects = %s" if object_label else ""
    type_clause_bare = "AND objects = %s" if object_label else ""
    type_params = [object_label] if object_label else []

    camera_clause = "AND re.camera = %s" if camera else ""
    camera_clause_bare = "AND camera = %s" if camera else ""
    camera_params = [camera] if camera else []

    visits_camera_clause = "AND cameras = %s" if camera else ""
    visits_camera_params = [camera] if camera else []

    counts = {
        "sightings": _execute(
            f"""
            SELECT count(*)::int AS c FROM yard_stats.sightings s
            JOIN yard_stats.raw_events re ON re.id = s.raw_event_id
            WHERE re.start_ts < %s {type_clause} {camera_clause}
            """,
            [cutoff, *type_params, *camera_params], fetch=True,
        )[0]["c"],
        "visit_summaries": 0 if object_label else _execute(
            f"""
            SELECT count(*)::int AS c FROM yard_stats.visit_summaries vsum
            JOIN yard_stats.visits v ON v.id = vsum.visit_id
            WHERE v.start_ts < %s {visits_camera_clause}
            """,
            [cutoff, *visits_camera_params], fetch=True,
        )[0]["c"],
        "visits": 0 if object_label else _execute(
            f"SELECT count(*)::int AS c FROM yard_stats.visits WHERE start_ts < %s {visits_camera_clause}",
            [cutoff, *visits_camera_params], fetch=True,
        )[0]["c"],
        "raw_events": _execute(
            f"SELECT count(*)::int AS c FROM yard_stats.raw_events WHERE start_ts < %s {type_clause_bare} {camera_clause_bare}",
            [cutoff, *type_params, *camera_params], fetch=True,
        )[0]["c"],
    }

    video_paths = [
        row["video_path"] for row in _execute(
            f"SELECT video_path FROM yard_stats.raw_events WHERE start_ts < %s AND video_path IS NOT NULL {type_clause_bare} {camera_clause_bare}",
            [cutoff, *type_params, *camera_params], fetch=True,
        )
    ]
    # raw_events.image_path (STORE_EVENT_IMAGES) -- single-object-type-per-row, so this applies
    # under an object_label-scoped purge too.
    video_paths += [
        row["image_path"] for row in _execute(
            f"SELECT image_path FROM yard_stats.raw_events WHERE start_ts < %s AND image_path IS NOT NULL {type_clause_bare} {camera_clause_bare}",
            [cutoff, *type_params, *camera_params], fetch=True,
        )
    ]
    if not object_label:
        video_paths += [
            row["video_path"] for row in _execute(
                f"SELECT video_path FROM yard_stats.visits WHERE start_ts < %s AND video_path IS NOT NULL {visits_camera_clause}",
                [cutoff, *visits_camera_params], fetch=True,
            )
        ]
    counts["video_files"] = len(video_paths)

    if execute:
        deleted_files = _delete_video_files(video_paths)
        _execute(
            f"""
            DELETE FROM yard_stats.sightings WHERE raw_event_id IN (
                SELECT id FROM yard_stats.raw_events WHERE start_ts < %s {type_clause_bare} {camera_clause_bare}
            )
            """,
            [cutoff, *type_params, *camera_params],
        )
        if not object_label:
            # visit_summaries references visits(id) with no ON DELETE CASCADE -- must go before
            # the visits DELETE below, same reasoning as sightings above. Skipped entirely under
            # an object_label-scoped purge (visits/visit_summaries are never touched -- see above).
            _execute(
                f"""
                DELETE FROM yard_stats.visit_summaries WHERE visit_id IN (
                    SELECT id FROM yard_stats.visits WHERE start_ts < %s {visits_camera_clause}
                )
                """,
                [cutoff, *visits_camera_params],
            )
            # raw_events.visit_id references visits(id) -- the opposite direction from the delete
            # order below (visits before raw_events); decouple first so a visit about to be deleted
            # can never still have a raw_event pointing at it, same reasoning as
            # run_retention_cleanup's identical fix.
            _execute(
                f"""
                UPDATE yard_stats.raw_events SET visit_id = NULL WHERE visit_id IN (
                    SELECT id FROM yard_stats.visits WHERE start_ts < %s {visits_camera_clause}
                )
                """,
                [cutoff, *visits_camera_params],
            )
            _execute(
                f"DELETE FROM yard_stats.visits WHERE start_ts < %s {visits_camera_clause}",
                [cutoff, *visits_camera_params],
            )
        _execute(
            f"DELETE FROM yard_stats.raw_events WHERE start_ts < %s {type_clause_bare} {camera_clause_bare}",
            [cutoff, *type_params, *camera_params],
        )
        logger.info(
            "Ad-hoc purge executed (cutoff=%s, object_label=%s, camera=%s, counts=%s, video_files_deleted=%s)",
            cutoff, object_label, camera, counts, deleted_files,
        )

    return counts


def build_event_selection(
    event_ids: list[int] | None = None,
    camera: str | None = None,
    object_label: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    max_duration_seconds: float | None = None,
    ai_status: str | None = None,
    q: str | None = None,
) -> tuple[str, list]:
    """WHERE clause (over yard_stats.raw_events) + params for the selective-delete family.

    Explicit event_ids are AUTHORITATIVE: when given, they are the entire selection and every
    other filter is ignored. That keeps "delete exactly what I ticked in the preview grid" honest
    -- the preview and the delete must select the identical rows, and re-applying a time filter to
    an explicit id list could silently drop one between previewing it and confirming (a row can
    age past the window in between).
    """
    if event_ids:
        return "re.id = ANY(%s)", [list(event_ids)]

    clauses: list[str] = []
    params: list = []
    if camera:
        clauses.append("re.camera = %s")
        params.append(camera)
    if object_label:
        clauses.append("re.objects = %s")
        params.append(object_label)
    if start:
        clauses.append("re.start_ts >= %s")
        params.append(start)
    if end:
        clauses.append("re.start_ts <= %s")
        params.append(end)
    if max_duration_seconds is not None:
        # The flicker signature: a tracked-object lifecycle far too short to be real activity.
        # See CLAUDE.md's min_event_duration_seconds notes -- confirmed live that repeated
        # re-detections of one parked car cluster at a few seconds each.
        clauses.append("EXTRACT(EPOCH FROM (re.end_ts - re.start_ts)) <= %s")
        params.append(max_duration_seconds)
    if ai_status:
        clauses.append("re.ai_status = %s")
        params.append(ai_status)
    if q:
        # Free-text over the AI's own description, same substring match GET /events' own `q` uses.
        # An EXISTS against sightings rather than a JOIN, so an event with more than one sighting
        # row can never be selected twice (nothing at the schema level enforces one-per-event).
        clauses.append(
            "EXISTS (SELECT 1 FROM yard_stats.sightings s "
            "WHERE s.raw_event_id = re.id AND s.description ILIKE %s)"
        )
        params.append(f"%{q}%")
    if not clauses:
        # Refuse an unbounded match rather than silently offering to delete the whole table.
        raise ValueError("at least one filter (or an explicit event_ids list) is required")
    return " AND ".join(clauses), params


def preview_event_deletion(limit: int = 200, offset: int = 0, **selection) -> dict:
    """What delete_events(execute=True) would remove, plus one page of it for the admin grid.

    Same dry-run-first shape /retention/purge already uses, but selective rather than
    age-based: the caller narrows with filters, eyeballs the sample, then confirms with the
    explicit ids it actually wants gone.

    `events` is always the FULL match count regardless of limit/offset, so the caller can page
    through a large cleanup (ceil(events / limit) pages) rather than being capped at whatever one
    request returns. Ordering is stable (start_ts DESC, id DESC) so paging doesn't reshuffle rows
    underneath the operator -- start_ts alone is not unique enough, since flicker re-detections of
    one parked car can share a timestamp to the microsecond.
    """
    where, params = build_event_selection(**selection)
    counts = _execute(
        f"""
        SELECT count(*)::int AS events,
               count(video_path)::int AS video_files,
               count(image_path)::int AS image_files
        FROM yard_stats.raw_events re WHERE {where}
        """,
        params, fetch=True,
    )[0]
    sightings = _execute(
        f"SELECT count(*)::int AS c FROM yard_stats.sightings WHERE raw_event_id IN "
        f"(SELECT re.id FROM yard_stats.raw_events re WHERE {where})",
        params, fetch=True,
    )[0]["c"]
    # Visits that would be left with no linked events at all once this selection is deleted --
    # the ones delete_events sweeps. Counted here so the preview can warn about them up front.
    emptied_visits = _execute(
        f"""
        SELECT count(*)::int AS c FROM yard_stats.visits v
        WHERE EXISTS (SELECT 1 FROM yard_stats.raw_events re WHERE re.visit_id = v.id AND ({where}))
          AND NOT EXISTS (
              SELECT 1 FROM yard_stats.raw_events re
              WHERE re.visit_id = v.id AND NOT ({where})
          )
        """,
        params + params, fetch=True,
    )[0]["c"]
    sample = _execute(
        f"""
        SELECT re.id, re.camera, re.objects, re.start_ts, re.end_ts,
               EXTRACT(EPOCH FROM (re.end_ts - re.start_ts))::float AS duration_seconds,
               re.ai_status, re.visit_id,
               (re.crop_image_base64 IS NOT NULL OR re.image_path IS NOT NULL) AS has_image,
               (re.video_path IS NOT NULL) AS has_video,
               s.description
        FROM yard_stats.raw_events re
        LEFT JOIN yard_stats.sightings s ON s.raw_event_id = re.id
        WHERE {where}
        ORDER BY re.start_ts DESC, re.id DESC
        LIMIT %s OFFSET %s
        """,
        params + [limit, offset], fetch=True,
    )
    return {
        "events": counts["events"],
        "sightings": sightings,
        "video_files": counts["video_files"],
        "image_files": counts["image_files"],
        # Same "would be / were removed" meaning `events` and `sightings` carry, so the preview
        # and the confirmed result have one identical shape.
        "visits": emptied_visits,
        "sample": sample,
        # True when this page is not the whole match -- i.e. there is more to page through.
        "sample_truncated": counts["events"] > offset + len(sample),
        "limit": limit,
        "offset": offset,
    }


def delete_events(**selection) -> dict:
    """Permanently delete the selected raw_events, then sweep any visit they emptied.

    Deliberately NOT a variant of purge_older_than: that one is age-based housekeeping, this is
    "these specific rows are wrong, remove them". The FK-safe order is the same idea though --
    children before parents, and raw_events.visit_id decoupled before its visit goes.

    The selection is resolved to concrete ids ONCE, up front, and every later statement works from
    that id list rather than re-running the filter. That is not just tidiness: the `q` filter
    matches through the sightings table, and sightings are deleted before their events -- so
    re-evaluating the filter for the raw_events DELETE would find nothing left to match and delete
    zero rows, while their sightings were already gone (confirmed against a real database: 7
    sightings deleted, 0 events). Resolving first makes the whole operation independent of what
    earlier statements in the same transaction have already changed.

    Everything runs in ONE transaction, unlike the age-based purges (which predate the connection
    pool and issue each statement on its own). A selective delete is small and interactive, so a
    half-applied one -- sightings gone but their events still present -- would be worse than
    failing outright. File deletion happens after the commit, since it cannot be rolled back.
    """
    where, params = build_event_selection(**selection)

    with _checkout_connection(autocommit=False) as conn:
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                # Snapshot the selection: ids to delete, plus the files they own.
                cur.execute(
                    f"SELECT re.id, re.video_path, re.image_path FROM yard_stats.raw_events re WHERE {where}",
                    params,
                )
                target_rows = cur.fetchall()
                target_ids = [row["id"] for row in target_rows]
                files = [p for row in target_rows for p in (row["video_path"], row["image_path"]) if p]

                if not target_ids:
                    conn.commit()
                    return {"events": 0, "sightings": 0, "visits": 0, "files_deleted": 0}

                # Visits whose every linked event is in this selection -- computed from the id
                # list for the same reason as above, so it can't shift as rows are deleted.
                cur.execute(
                    """
                    SELECT v.id, v.video_path FROM yard_stats.visits v
                    WHERE EXISTS (
                              SELECT 1 FROM yard_stats.raw_events re
                              WHERE re.visit_id = v.id AND re.id = ANY(%s)
                          )
                      AND NOT EXISTS (
                              SELECT 1 FROM yard_stats.raw_events re
                              WHERE re.visit_id = v.id AND NOT (re.id = ANY(%s))
                          )
                    """,
                    (target_ids, target_ids),
                )
                orphan_rows = cur.fetchall()
                orphan_visit_ids = [row["id"] for row in orphan_rows]
                files += [row["video_path"] for row in orphan_rows if row["video_path"]]

                cur.execute(
                    "DELETE FROM yard_stats.sightings WHERE raw_event_id = ANY(%s)", (target_ids,),
                )
                deleted_sightings = cur.rowcount

                cur.execute("DELETE FROM yard_stats.raw_events WHERE id = ANY(%s)", (target_ids,))
                deleted_events = cur.rowcount

                deleted_visits = 0
                if orphan_visit_ids:
                    # Children first -- neither table has ON DELETE CASCADE.
                    cur.execute(
                        "DELETE FROM yard_stats.visit_summaries WHERE visit_id = ANY(%s)",
                        (orphan_visit_ids,),
                    )
                    # Any raw_event still pointing at these visits was NOT part of this selection
                    # by definition (that is what made the visit an orphan), so there should be
                    # none -- but decouple defensively rather than trust the subquery, since a
                    # concurrent insert could have linked one in between.
                    cur.execute(
                        "UPDATE yard_stats.raw_events SET visit_id = NULL WHERE visit_id = ANY(%s)",
                        (orphan_visit_ids,),
                    )
                    cur.execute("DELETE FROM yard_stats.visits WHERE id = ANY(%s)", (orphan_visit_ids,))
                    deleted_visits = cur.rowcount
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    deleted_files = _delete_video_files(files)
    logger.info(
        "Selective delete executed (events=%s, sightings=%s, emptied_visits=%s, files=%s)",
        deleted_events, deleted_sightings, deleted_visits, deleted_files,
    )
    return {
        "events": deleted_events,
        "sightings": deleted_sightings,
        "visits": deleted_visits,
        "files_deleted": deleted_files,
    }


def purge_media_older_than(
    cutoff: datetime,
    execute: bool,
    object_label: str | None = None,
    camera: str | None = None,
    delete_video: bool = True,
    delete_snapshots: bool = False,
    delete_event_images: bool = True,
) -> dict:
    # POST /retention/purge's only_media=true mode (the default) -- clears stored media for rows
    # older than cutoff, but keeps the rows themselves and every text field on them (AI analysis,
    # embeddings) intact and searchable. Unlike purge_older_than, this never touches
    # sightings/visit_summaries at all -- those tables carry no media columns of their own, only
    # text.
    #
    # Three independently toggleable categories -- video (raw_events.video_path + visits.video_path,
    # the actual files on disk), snapshots (raw_events.crop_image_base64, "Event Snapshots" -- the
    # small AI-facing copy), and event images (raw_events.image_path, STORE_EVENT_IMAGES -- the
    # events stage's own full-resolution crop). Defaults (video and event images on, snapshots off)
    # match this project's own judgment on which artifacts are safe to routinely discard (large,
    # rarely revisited) vs. which are worth keeping longer (small, still useful for a quick visual
    # check). Unlike the old alert-images flag this replaced, event images live on raw_events (a
    # single-object-type-per-row concept), so object_label scoping applies to it cleanly -- no
    # visits-only exemption needed.
    #
    # object_label (optional): only raw_events are filtered by it -- visits (which can span
    # multiple object types in one row) are never touched at all when object_label is set, since
    # there's no single-type-safe way to decide a multi-type visit's own media belongs to just one
    # purge.
    #
    # camera (optional), unlike object_label, DOES apply to visits too -- visit grouping is
    # per-camera only (see "Visit grouping" in CLAUDE.md), so visits.cameras is always a single,
    # unambiguous value, with none of object_label's multi-type-per-visit ambiguity.
    type_clause = "AND objects = %s" if object_label else ""
    type_params = [object_label] if object_label else []

    camera_clause = "AND camera = %s" if camera else ""
    camera_params = [camera] if camera else []

    visits_camera_clause = "AND cameras = %s" if camera else ""
    visits_camera_params = [camera] if camera else []

    # Preview counts are always computed for both categories regardless of which are actually
    # selected -- lets the admin dashboard show the full picture before the caller decides what to
    # check, without a separate round-trip per checkbox toggle. Only the checked categories are
    # actually touched below when execute=True.
    counts = {
        "raw_events_video_files": _execute(
            f"SELECT count(*)::int AS c FROM yard_stats.raw_events WHERE start_ts < %s AND video_path IS NOT NULL {type_clause} {camera_clause}",
            [cutoff, *type_params, *camera_params], fetch=True,
        )[0]["c"],
        "raw_events_snapshots": _execute(
            f"SELECT count(*)::int AS c FROM yard_stats.raw_events WHERE start_ts < %s AND crop_image_base64 IS NOT NULL {type_clause} {camera_clause}",
            [cutoff, *type_params, *camera_params], fetch=True,
        )[0]["c"],
        "raw_events_image_files": _execute(
            f"SELECT count(*)::int AS c FROM yard_stats.raw_events WHERE start_ts < %s AND image_path IS NOT NULL {type_clause} {camera_clause}",
            [cutoff, *type_params, *camera_params], fetch=True,
        )[0]["c"],
        "visits_video_files": 0 if object_label else _execute(
            f"SELECT count(*)::int AS c FROM yard_stats.visits WHERE start_ts < %s AND video_path IS NOT NULL {visits_camera_clause}",
            [cutoff, *visits_camera_params], fetch=True,
        )[0]["c"],
    }

    if execute:
        deleted_files = 0
        if delete_video:
            video_paths = [
                row["video_path"] for row in _execute(
                    f"SELECT video_path FROM yard_stats.raw_events WHERE start_ts < %s AND video_path IS NOT NULL {type_clause} {camera_clause}",
                    [cutoff, *type_params, *camera_params], fetch=True,
                )
            ]
            if not object_label:
                video_paths += [
                    row["video_path"] for row in _execute(
                        f"SELECT video_path FROM yard_stats.visits WHERE start_ts < %s AND video_path IS NOT NULL {visits_camera_clause}",
                        [cutoff, *visits_camera_params], fetch=True,
                    )
                ]
            deleted_files = _delete_video_files(video_paths)

        deleted_event_image_files = 0
        if delete_event_images:
            event_image_paths = [
                row["image_path"] for row in _execute(
                    f"SELECT image_path FROM yard_stats.raw_events WHERE start_ts < %s AND image_path IS NOT NULL {type_clause} {camera_clause}",
                    [cutoff, *type_params, *camera_params], fetch=True,
                )
            ]
            deleted_event_image_files = _delete_video_files(event_image_paths)

        # raw_events: video_path and/or crop_image_base64 (Event Snapshots) and/or image_path
        # (full-resolution event image) -- one UPDATE covering whichever toggles are actually on.
        re_sets, re_wheres = [], []
        if delete_video:
            re_sets.append("video_path = NULL")
            re_wheres.append("video_path IS NOT NULL")
        if delete_snapshots:
            re_sets.append("crop_image_base64 = NULL")
            re_wheres.append("crop_image_base64 IS NOT NULL")
        if delete_event_images:
            re_sets.append("image_path = NULL")
            re_wheres.append("image_path IS NOT NULL")
        if re_sets:
            _execute(
                f"""
                UPDATE yard_stats.raw_events SET {', '.join(re_sets)}
                WHERE start_ts < %s AND ({' OR '.join(re_wheres)}) {type_clause} {camera_clause}
                """,
                [cutoff, *type_params, *camera_params],
            )

        # visits: video_path only -- never touched at all when object_label is set, same reasoning
        # as the counts above.
        if delete_video and not object_label:
            _execute(
                f"""
                UPDATE yard_stats.visits SET video_path = NULL
                WHERE start_ts < %s AND video_path IS NOT NULL {visits_camera_clause}
                """,
                [cutoff, *visits_camera_params],
            )

        counts["video_files_deleted"] = deleted_files
        counts["event_image_files_deleted"] = deleted_event_image_files
        logger.info(
            "Media-only purge executed (cutoff=%s, object_label=%s, camera=%s, delete_video=%s, "
            "delete_snapshots=%s, delete_event_images=%s, counts=%s)",
            cutoff, object_label, camera, delete_video, delete_snapshots, delete_event_images, counts,
        )

    return counts


def _build_events_query(
    object_type: str | None = None,
    camera: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    crop_status: str | None = None,
    ai_status: str | None = None,
    video_status: str | None = None,
    has_media: bool = True,
    event_id: int | None = None,
    q: str | None = None,
    visit_id: int | None = None,
) -> tuple[str, list]:
    # Factored out of list_events so count_events can reuse the exact same filters (LIMIT/OFFSET-
    # free) rather than re-deriving them in a parallel function that could silently drift out of
    # sync with list_events' own filtering over time.
    clauses = []
    params: list = []
    join = ""
    if q and q.strip():
        # Free-text search across the AI analysis result, not raw_events itself -- only ever
        # matches rows that already have a sighting (i.e. ai_status already 'done'), so it
        # composes fine with has_media's default (those rows always have an image already, by the
        # same crop_status='done' invariant everything else here relies on).
        join = "LEFT JOIN yard_stats.sightings s ON s.raw_event_id = re.id"
        term = f"%{q.strip()}%"
        clauses.append("s.description ILIKE %s")
        params.append(term)
    if has_media and event_id is None and visit_id is None:
        # Default view: hide rows with neither a crop image nor a stored video (crop_status not
        # yet 'done' -- including the 'skipped' rows has_snapshot=false produces, which will never
        # get one) so the grid isn't full of cards with nothing to show. In practice video_path is
        # never set without crop_image_base64 already being set too (claim_video_batch only claims
        # crop_status='done' rows), so this is currently equivalent to crop-image-only, but checks
        # both so it stays correct if that invariant ever changes. Pass has_media=false to see
        # everything. Skipped entirely when event_id/visit_id is given -- searching for one
        # specific known event, or every event linked to one specific visit, should find them
        # regardless of whether they have media yet, same reasoning as event_id bypassing the time
        # window at the API layer.
        clauses.append("(re.crop_image_base64 IS NOT NULL OR re.image_path IS NOT NULL OR re.video_path IS NOT NULL)")
    if event_id is not None:
        clauses.append("re.id = %s")
        params.append(event_id)
    if visit_id is not None:
        # Every raw_event linked to one specific visit -- the web UI's visit lightbox uses this to
        # show all connected det_ids alongside the visit-level alert analysis, not just the
        # deduped AI-analyzed representatives get_sightings_for_visit already returns.
        clauses.append("re.visit_id = %s")
        params.append(visit_id)
    if object_type:
        # Comma-separated ("car,truck") or a single value -- "all"/omitted means no filter.
        # `objects` is a free-text label (see mqtt_ingest.parse_payload: Frigate's single
        # `after.label` per row today, not an actual joined multi-label list), so this matches
        # on exact equality against any of the requested types rather than an array/substring op.
        types = [t.strip() for t in object_type.split(",") if t.strip() and t.strip().lower() != "all"]
        if types:
            clauses.append("re.objects = ANY(%s)")
            params.append(types)
    if camera:
        clauses.append("re.camera = %s")
        params.append(camera)
    if start:
        clauses.append("re.start_ts >= %s")
        params.append(start)
    if end:
        clauses.append("re.start_ts <= %s")
        params.append(end)
    if crop_status:
        clauses.append("re.crop_status = %s")
        params.append(crop_status)
    if ai_status:
        clauses.append("re.ai_status = %s")
        params.append(ai_status)
    if video_status:
        clauses.append("re.video_status = %s")
        params.append(video_status)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    query = f"""
        SELECT DISTINCT re.id, re.camera, re.zone, re.objects, re.start_ts, re.end_ts,
               re.crop_status, re.ai_status, re.video_status,
               re.sub_label, re.score, (re.video_path IS NOT NULL) AS has_video,
               (re.crop_image_base64 IS NOT NULL OR re.image_path IS NOT NULL) AS has_image
        FROM yard_stats.raw_events re
        {join}
        {where}
        ORDER BY re.start_ts DESC
    """
    return query, params


def list_events(
    object_type: str | None = None,
    camera: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    crop_status: str | None = None,
    ai_status: str | None = None,
    video_status: str | None = None,
    has_media: bool = True,
    event_id: int | None = None,
    q: str | None = None,
    limit: int = 20,
    offset: int = 0,
    visit_id: int | None = None,
) -> list:
    query, params = _build_events_query(
        object_type, camera, start, end, crop_status, ai_status, video_status, has_media, event_id, q, visit_id,
    )
    return _execute(f"{query} LIMIT %s OFFSET %s", params + [limit, offset], fetch=True)


def count_events(
    object_type: str | None = None,
    camera: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    crop_status: str | None = None,
    ai_status: str | None = None,
    video_status: str | None = None,
    has_media: bool = True,
    event_id: int | None = None,
    q: str | None = None,
    visit_id: int | None = None,
) -> int:
    # Same filters as list_events, no LIMIT/OFFSET -- lets the web UI show "page X of Y" instead
    # of just "there might be more" (e.g. by comparing len(events) to limit).
    query, params = _build_events_query(
        object_type, camera, start, end, crop_status, ai_status, video_status, has_media, event_id, q, visit_id,
    )
    rows = _execute(f"SELECT COUNT(*) AS count FROM ({query}) AS sub", params, fetch=True)
    return rows[0]["count"]


def _build_visits_query(
    object_type: str | None = None,
    camera: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    q: str | None = None,
) -> tuple[str, list]:
    # Factored out of list_visits so count_visits can reuse the exact same filters (LIMIT/OFFSET-
    # free) rather than re-deriving them in a parallel function that could silently drift out of
    # sync with list_visits' own filtering over time.
    # Comparison view alongside list_events -- one row per Frigate review/alert segment instead
    # of one per raw_event, so duplicate det_ids from tracker re-ID/label flicker collapse into a
    # single row. representative_event_id is the earliest-linked raw_event (row_number() = 1,
    # ordered by start_ts then id) -- the simplest deterministic choice for a first comparison
    # pass, not a "best crop" heuristic (that's a separate, later decision if this view leads to
    # actually deduping AI-queue/Telegram work). event_count via a window COUNT(*) OVER (PARTITION
    # BY v.id), same partition as the row_number, so both come from a single pass over `linked`.
    # video_status/has_video describe the VISIT's own video (STORE_VIDEO_ALERTS/
    # alert_video_worker.py), not the representative raw_event's -- those are two entirely
    # separate video flows/storage locations; get_event_video only ever serves a raw_event's
    # video_path, never a visit's, so the web UI needs a different endpoint for visit playback
    # (see GET /media/video/visit/{visit_id}).
    clauses = []
    params: list = []
    if object_type:
        # && (array overlap) -- true if the visit's objects (a comma-joined list, since a review
        # segment can span more than one label, e.g. "car,truck" from a re-ID label flip) share
        # any element with the requested types, same "match any of the requested types" semantics
        # as list_events' object_type filter.
        types = [t.strip() for t in object_type.split(",") if t.strip() and t.strip().lower() != "all"]
        if types:
            clauses.append("string_to_array(v.objects, ',') && %s")
            params.append(types)
    if camera:
        clauses.append("v.cameras = %s")
        params.append(camera)
    if start:
        clauses.append("v.start_ts >= %s")
        params.append(start)
    if end:
        clauses.append("v.start_ts <= %s")
        params.append(end)
    if q and q.strip():
        # Matches a visit if ANY of its linked raw_events has a sighting whose AI analysis text
        # matches, OR the visit's own synthesized summary (visit_summary_worker.py) matches --
        # same ILIKE substring match as GET /events' own q. Both are EXISTS subqueries against a
        # fresh join, not a condition on the `re` row already joined into `linked` below -- a visit
        # can group several distinct events (e.g. a car and a person), and the match might come
        # from any one of them (or the summary) rather than whichever row_number picks as the
        # representative, so this can't be a plain per-row filter without breaking event_count/rn
        # (which need every linked event, matching or not).
        term = f"%{q.strip()}%"
        clauses.append("""
        (
            EXISTS (
                SELECT 1 FROM yard_stats.raw_events re2
                JOIN yard_stats.sightings s2 ON s2.raw_event_id = re2.id
                WHERE re2.visit_id = v.id AND s2.description ILIKE %s
            )
            OR EXISTS (
                SELECT 1 FROM yard_stats.visit_summaries vsum2
                WHERE vsum2.visit_id = v.id AND vsum2.summary ILIKE %s
            )
        )
        """)
        params.append(term)
        params.append(term)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    query = f"""
        WITH linked AS (
            SELECT
                v.id AS visit_id, v.zone, v.objects, v.cameras, v.camera_count,
                v.start_ts AS visit_start_ts, v.end_ts AS visit_end_ts,
                v.video_status AS visit_video_status,
                (v.video_path IS NOT NULL) AS visit_has_video,
                re.id AS event_id, re.ai_status, re.crop_status,
                (re.crop_image_base64 IS NOT NULL OR re.image_path IS NOT NULL) AS event_has_image,
                row_number() OVER (PARTITION BY v.id ORDER BY re.start_ts ASC, re.id ASC) AS rn,
                count(*) OVER (PARTITION BY v.id) AS event_count
            FROM yard_stats.visits v
            JOIN yard_stats.raw_events re ON re.visit_id = v.id
            {where}
        )
        SELECT visit_id AS id, zone, objects, cameras, camera_count,
               visit_start_ts AS start_ts, visit_end_ts AS end_ts, event_count,
               event_id AS representative_event_id, ai_status, crop_status,
               visit_video_status AS video_status,
               event_has_image AS has_image, visit_has_video AS has_video
        FROM linked
        WHERE rn = 1
        ORDER BY visit_start_ts DESC
    """
    return query, params


def list_visits(
    object_type: str | None = None,
    camera: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    q: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> list:
    query, params = _build_visits_query(object_type, camera, start, end, q)
    return _execute(f"{query} LIMIT %s OFFSET %s", params + [limit, offset], fetch=True)


def count_visits(
    object_type: str | None = None,
    camera: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    q: str | None = None,
) -> int:
    # Same filters as list_visits, no LIMIT/OFFSET -- lets the web UI show "page X of Y".
    query, params = _build_visits_query(object_type, camera, start, end, q)
    rows = _execute(f"SELECT COUNT(*) AS count FROM ({query}) AS sub", params, fetch=True)
    return rows[0]["count"]


def get_sightings(
    camera: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    object_label: str | None = None,
    q: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> list:
    # Replaces the former get_vehicle_sightings/get_person_sightings split -- one universal list,
    # optionally narrowed to a specific Frigate label (object_label) rather than a fixed type.
    # q is a free-text substring match across description -- the old vehicle-only plate_text
    # filter doesn't apply anymore now that plate text (if the prompt asked for it) just lives
    # inside description like everything else; q covers that and anything else equally.
    clauses = []
    params: list = []
    if camera:
        clauses.append("re.camera = %s")
        params.append(camera)
    if start:
        clauses.append("re.start_ts >= %s")
        params.append(start)
    if end:
        clauses.append("re.start_ts <= %s")
        params.append(end)
    if object_label:
        clauses.append("s.object_label = %s")
        params.append(object_label)
    if q:
        clauses.append("s.description ILIKE %s")
        params.append(f"%{q}%")

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.extend([limit, offset])
    return _execute(
        f"""
        SELECT s.id, s.raw_event_id, re.camera, re.zone, re.start_ts, s.object_label, s.description
        FROM yard_stats.sightings s
        JOIN yard_stats.raw_events re ON re.id = s.raw_event_id
        {where}
        ORDER BY re.start_ts DESC
        LIMIT %s OFFSET %s
        """,
        params,
        fetch=True,
    )


def get_stats_summary(start: datetime, end: datetime) -> dict:
    total_events = _execute(
        "SELECT count(*)::int AS c FROM yard_stats.raw_events WHERE start_ts >= %s AND start_ts <= %s",
        (start, end), fetch=True,
    )[0]["c"]
    total_sightings = _execute(
        """
        SELECT count(*)::int AS c FROM yard_stats.sightings s
        JOIN yard_stats.raw_events re ON re.id = s.raw_event_id
        WHERE re.start_ts >= %s AND re.start_ts <= %s
        """,
        (start, end), fetch=True,
    )[0]["c"]
    by_camera = _execute(
        """
        SELECT camera, count(*)::int AS count FROM yard_stats.raw_events
        WHERE start_ts >= %s AND start_ts <= %s
        GROUP BY camera ORDER BY count DESC
        """,
        (start, end), fetch=True,
    )
    by_object_type = _execute(
        """
        SELECT objects, count(*)::int AS count FROM yard_stats.raw_events
        WHERE start_ts >= %s AND start_ts <= %s
        GROUP BY objects ORDER BY count DESC
        """,
        (start, end), fetch=True,
    )
    by_day = _execute(
        """
        SELECT to_char(date_trunc('day', start_ts), 'YYYY-MM-DD') AS day, count(*)::int AS count
        FROM yard_stats.raw_events
        WHERE start_ts >= %s AND start_ts <= %s
        GROUP BY 1 ORDER BY 1
        """,
        (start, end), fetch=True,
    )
    return {
        "start": start,
        "end": end,
        "total_events": total_events,
        "total_sightings": total_sightings,
        "by_camera": by_camera,
        "by_object_type": by_object_type,
        "by_day": by_day,
    }


def claim_ai_batch(
    object_types: list[str],
    parallel_limit: int,
    stale_minutes: int,
    max_age_hours: float | None = None,
    require_video: bool = False,
    only_visit_representative: bool = False,
    visits_only: bool = False,
) -> list:
    # Replaces what used to be four separate n8n nodes (Reap Stale Processing Items, Count
    # In-Progress Items, Check Capacity, Claim Next Batch) with one call. Same FOR UPDATE SKIP
    # LOCKED race-safety as every other claim in this project.
    _execute(
        """
        UPDATE yard_stats.raw_events
        SET ai_status = 'retry', ai_status_changed_at = now()
        WHERE ai_status = 'processing'
          AND ai_status_changed_at < now() - (%s * interval '1 minute')
        """,
        (stale_minutes,),
    )
    in_progress = _execute(
        "SELECT count(*)::int AS c FROM yard_stats.raw_events WHERE ai_status = 'processing'",
        fetch=True,
    )[0]["c"]
    available_capacity = max(0, parallel_limit - in_progress)
    if available_capacity == 0:
        return []

    # ORDER BY created_at DESC (not ASC) -- newest-eligible-first, one shared queue across every
    # requested object_type (no separate car/person ordering). This is a deliberate priority
    # inversion from a plain FIFO queue: when there are more eligible rows than capacity, the
    # most recent ones win and older rows keep waiting; only once the backlog drops below
    # available_capacity do older rows get swept up too (the LIMIT stops cutting them off). Bursty
    # incoming traffic (e.g. a bunch of car events) then naturally deprioritizes stale backlog
    # instead of processing strictly in arrival order.
    #
    # CTE, not a plain `WHERE id IN (SELECT ... LIMIT %s FOR UPDATE SKIP LOCKED)` subquery -- see
    # claim_next_batch's comment for why (confirmed the subquery form over-claims past `limit`,
    # i.e. past available_capacity here -- exactly the cap this function exists to enforce).
    # require_video=true adds AND video_status = 'done' -- claim_video_batch only ever claims
    # crop_status='done' rows, so this is strictly narrower than the default (image guaranteed
    # either way), for a future workflow that wants both artifacts ready before processing rather
    # than just the image. The VLM call itself still only ever uses the image -- no model in this
    # setup analyzes video directly -- this only changes which rows are eligible to claim.
    video_clause = "AND video_status = 'done'" if require_video else ""
    # only_visit_representative=true ("source=visits" on POST /ai-queue/claim) skips analyzing
    # every duplicate det_id a visit grouped together -- only one representative raw_event per
    # distinct object type within a visit is eligible (partitioned by (visit_id, objects), not
    # visit_id alone), plus every raw_event that was never grouped into a visit at all (visit_id IS
    # NULL), so events Frigate's review never bundled still get analyzed one-to-one same as today.
    # Partitioning by object type too (not just visit_id) is deliberate: a visit's det_ids can be
    # several re-tracks of the *same* real object (tracker re-ID, label flicker -- the case this
    # dedup was originally built for) or genuinely distinct simultaneous objects (a car and a
    # person in the same visit). Partitioning by visit_id alone collapsed both cases down to a
    # single analyzed event, silently dropping a whole object type whenever a visit happened to
    # group more than one -- confirmed live: a visit with a car det_id and a person det_id only
    # ever got the earlier of the two analyzed, never both. Partitioning by (visit_id, objects)
    # keeps the original behavior for same-type duplicates (still just one analyzed event) while
    # giving each distinct object type in a visit its own representative. Deliberately doesn't
    # touch ai_status semantics or completion at all -- POST /sightings/vehicles|persons still mark
    # the exact same raw_event's ai_status='done' regardless of source, so this is purely a
    # claim-time filter, not a schema/queue change (no ai_status column added to visits).
    #
    # visits_only=true ("source=visits" + visits_only=true on POST /ai-queue/claim) narrows
    # further: drops the "OR visit_id IS NULL" fallback above entirely, so a raw_event Frigate's
    # review never grouped into a visit is never claimed by this call at all -- confirmed needed
    # in production: with the fallback on, an alerts-only n8n workflow still ends up analyzing
    # plain ungrouped events (in one real window, 201 of 215 raw_events had no visit_id at all,
    # so most of what little the alerts flow claimed was the fallback branch, not actual visits).
    # Only meaningful together with only_visit_representative -- ignored otherwise.
    visit_clause = ""
    if only_visit_representative:
        representative_subquery = """
            id = (
                SELECT re2.id FROM yard_stats.raw_events re2
                WHERE re2.visit_id = raw_events.visit_id
                  AND re2.objects = raw_events.objects
                ORDER BY re2.start_ts ASC, re2.id ASC
                LIMIT 1
            )
        """
        if visits_only:
            visit_clause = f"AND visit_id IS NOT NULL AND {representative_subquery}"
        else:
            visit_clause = f"AND (visit_id IS NULL OR {representative_subquery})"
    age_clause = ""
    params: list = [object_types]
    if max_age_hours is not None:
        age_clause = "AND created_at >= now() - (%s * interval '1 hour')"
        params.append(max_age_hours)
    params.append(available_capacity)
    rows = _execute(
        f"""
        WITH claimable AS (
            SELECT id FROM yard_stats.raw_events
            WHERE objects = ANY(%s) AND crop_status = 'done' AND ai_status IN ('new', 'retry')
            {video_clause}
            {visit_clause}
            {age_clause}
            ORDER BY created_at DESC
            LIMIT %s
            FOR UPDATE SKIP LOCKED
        )
        UPDATE yard_stats.raw_events
        SET ai_status = 'processing', ai_status_changed_at = now()
        FROM claimable
        WHERE yard_stats.raw_events.id = claimable.id
        RETURNING yard_stats.raw_events.*,
                  (yard_stats.raw_events.video_path IS NOT NULL) AS has_video,
                  (yard_stats.raw_events.crop_image_base64 IS NOT NULL OR yard_stats.raw_events.image_path IS NOT NULL) AS has_image
        """,
        params,
        fetch=True,
    )
    return rows


def complete_sighting(
    raw_event_id: int,
    object_label: str | None,
    description: str | None,
    embedding: list[float] | None = None,
) -> int:
    # Insert + mark ai_status='done' in one transaction -- replaces the old Insert Vehicle/Person
    # Sighting + Mark Done pair of n8n Postgres nodes, closing the gap where a crash between the
    # two left the row stuck 'processing' until the next reap. One universal function now --
    # object_label is just data on the row (whatever raw_events.objects said), not a branch;
    # there's no vehicle-vs-person split anywhere in this function or the table it writes to.
    # Own pooled connection for the whole transaction -- see record_visit's note.
    with _checkout_connection(autocommit=False) as conn:
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    """
                    INSERT INTO yard_stats.sightings (raw_event_id, object_label, description, embedding)
                    VALUES (%s, %s, %s, %s::vector)
                    RETURNING id
                    """,
                    (raw_event_id, object_label, description, _vector_literal(embedding)),
                )
                sighting_id = cur.fetchone()["id"]
                cur.execute(
                    "UPDATE yard_stats.raw_events SET ai_status = 'done', ai_status_changed_at = now() WHERE id = %s",
                    (raw_event_id,),
                )
                # If this event belongs to a visit whose summary already ran (or was skipped/failed)
                # using an incomplete set of sightings -- e.g. this event previously failed, then got
                # requeued (see /admin/queue/requeue-failed) and only now succeeded -- reset that
                # visit's summary_status back to 'new' so visit_summary_worker recomputes it from the
                # now-fuller set of sightings, overriding the stale result. complete_visit_summary's
                # plain INSERT (not upsert) means the previous summary row still exists as history --
                # get_visit_summary's ORDER BY id DESC LIMIT 1 always surfaces the newest one. Only
                # resets a visit whose summary is itself in a terminal state (done/failed/skipped) --
                # never interrupts one that's still new/retry/processing, which is already going to
                # (re)compute against whatever's linked once it's next claimed.
                cur.execute(
                    """
                    UPDATE yard_stats.visits
                    SET summary_status = 'new', summary_status_changed_at = now(), summary_attempt_count = 0
                    WHERE id = (SELECT visit_id FROM yard_stats.raw_events WHERE id = %s)
                      AND summary_status IN ('done', 'failed', 'skipped')
                    """,
                    (raw_event_id,),
                )
            conn.commit()
            return sighting_id
        except Exception:
            conn.rollback()
            raise


def semantic_search_sightings(
    embedding: list[float],
    start: datetime | None = None,
    end: datetime | None = None,
    object_types: list[str] | None = None,
    limit: int = 10,
) -> list[dict]:
    # Cosine-distance ("<=>") ordered search across the one universal sightings table, filtered by
    # time range -- the agent resolves "last week"/"today" into concrete start/end itself (see
    # CLAUDE.md), this only ever ranks by semantic similarity *within* that already-resolved window,
    # same division of labor claim_ai_batch's own time filters already have. embedding IS NOT NULL
    # naturally excludes sightings from before this feature existed (or any run that didn't attach
    # one) -- they're simply not semantically searchable, not an error. object_types now filters by
    # the actual Frigate label (object_label) directly -- e.g. ["car", "dog"] -- rather than the
    # old pseudo-categories ("vehicle"/"person") the two-table split used to require.
    clauses = ["s.embedding IS NOT NULL"]
    params: list = [_vector_literal(embedding)]
    if start:
        clauses.append("re.start_ts >= %s")
        params.append(start)
    if end:
        clauses.append("re.start_ts <= %s")
        params.append(end)
    if object_types:
        clauses.append("s.object_label = ANY(%s)")
        params.append(object_types)
    where = " AND ".join(clauses)
    params.append(limit)
    return _execute(
        f"""
        SELECT s.id AS sighting_id, s.raw_event_id, re.start_ts, re.camera, re.objects,
               s.object_label, s.description, s.embedding <=> %s::vector AS distance
        FROM yard_stats.sightings s
        JOIN yard_stats.raw_events re ON re.id = s.raw_event_id
        WHERE {where}
        ORDER BY distance ASC
        LIMIT %s
        """,
        params,
        fetch=True,
    )


def semantic_search_combined(
    embedding: list[float],
    start: datetime | None = None,
    end: datetime | None = None,
    object_types: list[str] | None = None,
    limit: int = 20,
    source: str | None = None,
    max_distance: float | None = None,
    query_text: str | None = None,
    camera: str | None = None,
) -> list[dict]:
    # Web UI "Search" tab's own combined lookup -- unlike semantic_search_sightings above (the
    # n8n-facing endpoint's underlying function, left untouched so that existing contract never
    # shifts), this one can rank across BOTH sightings (events) and visit_summaries (visits) at
    # once, since the web UI wants "anything relevant," not one flow specifically. source=None
    # (the default) searches both, unioned and re-ranked together by distance; source="events" or
    # "visits" searches just that one table -- skipping the other branch's JOIN/WHERE entirely
    # rather than fetching then discarding, since a caller that already knows which flow it wants
    # shouldn't pay for the other half of the query.
    #
    # Each row is tagged `kind` ("event"/"visit") and `id` (that row's raw_event_id or visit_id) so
    # the caller can route a click to the right lightbox -- the two id spaces are independent
    # sequences (a raw_event id and a visit id can collide), so `kind` is required to disambiguate,
    # never optional. Also carries has_image/has_video/ai_status (the same fields
    # EventSummary/VisitSummary already expose) so the web UI can open a result straight into the
    # existing lightbox with no follow-up fetch -- there's no GET /visits/{id} single-item endpoint
    # to fetch those for a visit-kind result on demand, and adding one just to re-fetch what this
    # query can already compute in the same pass would be a slower, more roundabout path to the
    # same information.
    vector_literal = _vector_literal(embedding)
    branches = []
    params: list = []

    # Keyword matching is Postgres full-text search (websearch_to_tsquery over the generated,
    # GIN-indexed description_tsv/summary_tsv columns -- see schema.sql), not a regex. Whole words
    # with English stemming ("dogs" finds "dog"; "cat" never matches "indication"/"location", the
    # bug that once made a plain ILIKE fallback return 24 unrelated results), several words match
    # anywhere in the text rather than only as one adjacent phrase, and "quoted text" still
    # means an exact phrase (websearch syntax). A query made only of stop words ("the") parses to
    # an empty tsquery, which matches nothing -- the result is then pure semantic ranking.
    #
    # A keyword match also no longer requires an embedding: a row whose embedding is NULL (from
    # before semantic search existed, or an embed call that failed) is still found by its words,
    # with distance NULL (sorted after every row that has one).
    keyword = query_text.strip() if query_text and query_text.strip() else None
    tsquery_sql = "websearch_to_tsquery('english', %s)"

    def _branch_select_params() -> list:
        # Order matches the SELECT list: the distance CASE's vector, then keyword_match's query.
        p = [vector_literal]
        if keyword:
            p.append(keyword)
        return p

    def _presence_clause(embedding_col: str, tsv_col: str, branch_params: list) -> str:
        if keyword:
            branch_params.append(keyword)
            return f"({embedding_col} IS NOT NULL OR {tsv_col} @@ {tsquery_sql})"
        return f"{embedding_col} IS NOT NULL"

    if source in (None, "events"):
        branch_params: list = _branch_select_params()
        clauses = [_presence_clause("s.embedding", "s.description_tsv", branch_params)]
        if start:
            clauses.append("re.start_ts >= %s")
            branch_params.append(start)
        if end:
            clauses.append("re.start_ts <= %s")
            branch_params.append(end)
        if object_types:
            clauses.append("s.object_label = ANY(%s)")
            branch_params.append(object_types)
        if camera:
            clauses.append("re.camera = %s")
            branch_params.append(camera)
        keyword_select = f"(s.description_tsv @@ {tsquery_sql})" if keyword else "false"
        branches.append((
            f"""
            SELECT 'event' AS kind, re.id AS id, s.id AS sighting_id, re.start_ts, re.camera,
                   re.objects, s.object_label, s.description,
                   CASE WHEN s.embedding IS NULL THEN NULL ELSE s.embedding <=> %s::vector END AS distance,
                   (re.crop_image_base64 IS NOT NULL OR re.image_path IS NOT NULL) AS has_image,
                   (re.video_path IS NOT NULL) AS has_video, re.ai_status,
                   {keyword_select} AS keyword_match
            FROM yard_stats.sightings s
            JOIN yard_stats.raw_events re ON re.id = s.raw_event_id
            WHERE {' AND '.join(clauses)}
            """,
            branch_params,
        ))

    if source in (None, "visits"):
        # has_image falls back to the representative (earliest-linked) raw_event's own crop, same
        # convention GET /visits/{id}/thumbnail already applies server-side, so a search result
        # never hides a thumbnail that's actually fetchable. object_types filters by array-overlap
        # against v.objects (matching _build_visits_query's own semantics), not a single
        # object_label equality -- a whole-visit summary has no one type.
        branch_params = _branch_select_params()
        clauses = [_presence_clause("vsum.embedding", "vsum.summary_tsv", branch_params)]
        if start:
            clauses.append("v.start_ts >= %s")
            branch_params.append(start)
        if end:
            clauses.append("v.start_ts <= %s")
            branch_params.append(end)
        if object_types:
            clauses.append("string_to_array(v.objects, ',') && %s")
            branch_params.append(object_types)
        if camera:
            clauses.append("v.cameras = %s")
            branch_params.append(camera)
        keyword_select = f"(vsum.summary_tsv @@ {tsquery_sql})" if keyword else "false"
        branches.append((
            f"""
            SELECT 'visit' AS kind, v.id AS id, vsum.id AS sighting_id, v.start_ts, v.cameras AS camera,
                   v.objects, v.objects AS object_label, vsum.summary AS description,
                   CASE WHEN vsum.embedding IS NULL THEN NULL ELSE vsum.embedding <=> %s::vector END AS distance,
                   COALESCE((
                       SELECT re.crop_image_base64 IS NOT NULL OR re.image_path IS NOT NULL
                       FROM yard_stats.raw_events re
                       WHERE re.visit_id = v.id
                       ORDER BY re.start_ts ASC, re.id ASC
                       LIMIT 1
                   ), false) AS has_image,
                   (v.video_path IS NOT NULL) AS has_video, v.summary_status AS ai_status,
                   {keyword_select} AS keyword_match
            FROM yard_stats.visit_summaries vsum
            JOIN yard_stats.visits v ON v.id = vsum.visit_id
            WHERE {' AND '.join(clauses)}
            """,
            branch_params,
        ))

    for _query, branch_params in branches:
        params.extend(branch_params)
    combined = " UNION ALL ".join(q for q, _ in branches)

    # A keyword match always sorts ahead of every pure-distance row. A distance cutoff/ranking
    # alone can bury a description that literally contains the query words -- confirmed live:
    # "police car" was literally present in two real sightings that ranked 82nd and 1048th by
    # cosine distance against this deployment's small, general embedding model, and "...with a
    # small dog nearby" landed just past a 0.45 cutoff for query "dog". The keyword_match OR
    # below lets such rows past max_distance, and the ORDER BY keeps them from being truncated
    # by the LIMIT. The union is wrapped in a subquery because a bare UNION's ORDER BY can't
    # reference an expression, and max_distance filters a column computed inside it.
    sql = f"SELECT * FROM ({combined}) AS combined"
    if max_distance is not None:
        sql += " WHERE distance <= %s OR keyword_match"
        params.append(max_distance)
    sql += " ORDER BY keyword_match DESC, distance ASC NULLS LAST LIMIT %s"
    params.append(limit)
    return _execute(sql, params, fetch=True)


def fail_ai_event(event_id: int, max_attempts: int) -> dict:
    # Same retry-or-fail-with-cap CASE logic as n8n's old "Handle Failure (Retry or Fail)" node.
    rows = _execute(
        """
        UPDATE yard_stats.raw_events
        SET ai_attempt_count = ai_attempt_count + 1,
            ai_status = CASE WHEN ai_attempt_count + 1 >= %s THEN 'failed' ELSE 'retry' END,
            ai_status_changed_at = now()
        WHERE id = %s
        RETURNING ai_status, ai_attempt_count
        """,
        (max_attempts, event_id),
        fetch=True,
    )
    return rows[0]


def get_report_data(
    start: datetime, end: datetime, source: str = "events", include_image: bool = True,
    object_label: str | None = None,
) -> dict:
    # Same joins daily-report.json's two query nodes used to run directly -- filtered by
    # created_at (when the AI stage produced the sighting), not start_ts, matching that behavior.
    # source="visits" (the alerts-report workflow) applies the same dedup claim_ai_batch's
    # only_visit_representative does -- one representative raw_event's sighting per distinct
    # object type within a visit (partitioned by (visit_id, objects), not visit_id alone -- see
    # claim_ai_batch's comment), plus every sighting whose raw_event was never grouped into a
    # visit at all -- so re-tracked duplicates of the same real object (re-track, label flicker)
    # still collapse to one row, but a visit grouping genuinely distinct objects (e.g. a car and a
    # person) shows both instead of silently dropping one.
    visit_clause = ""
    crop_image_expr = "re.crop_image_base64"
    if source == "visits":
        visit_clause = """
        AND (
            re.visit_id IS NULL
            OR re.id = (
                SELECT re2.id FROM yard_stats.raw_events re2
                WHERE re2.visit_id = re.visit_id
                  AND re2.objects = re.objects
                ORDER BY re2.start_ts ASC, re2.id ASC
                LIMIT 1
            )
        )
        """
    # include_image=false drops the image entirely for a caller that wants the smallest possible
    # payload -- report.py's _img_cell already renders "(no image)" whenever crop_image_base64
    # comes back NULL, so no separate rendering path is needed for that case.
    if not include_image:
        crop_image_expr = "NULL"
    # visit_id is included so report.py can group a visit's sightings into one combined alert
    # entry (source="visits" only -- always NULL under source="events", where there's no grouping
    # concept and every sighting is its own entry). One universal query now -- object_label tells
    # report.py what kind of sighting each row is, there's no separate vehicles/persons split to
    # union or render differently.
    #
    # object_label param (optional) restricts the report to one Frigate object type -- e.g. a
    # "cars only" or "dogs only" report alongside the default "every type" report. Under
    # source="visits" this is a pure filter over which sightings are included in each visit's
    # group, same as any other WHERE clause here -- a visit spanning a car and a person, filtered
    # to "person", still groups by visit_id as normal, just with only the person sighting present.
    params: list = [start, end]
    label_clause = ""
    if object_label:
        label_clause = "AND s.object_label = %s"
        params.append(object_label)
    sightings = _execute(
        f"""
        SELECT re.id AS raw_event_id, re.visit_id, re.camera, re.zone, re.start_ts,
               {crop_image_expr} AS crop_image_base64,
               s.object_label, s.description
        FROM yard_stats.sightings s
        JOIN yard_stats.raw_events re ON re.id = s.raw_event_id
        WHERE s.created_at >= %s AND s.created_at <= %s
        {visit_clause}
        {label_clause}
        ORDER BY re.start_ts DESC
        """,
        params, fetch=True,
    )
    return {"sightings": sightings}


# ---- Scheduled Telegram reports (scheduled_reports.py) ----

def _report_type_clause(object_types: list[str] | None, exclude_object_types: list[str] | None,
                        column: str) -> tuple[str, list]:
    # Same include-or-exclude shape as claim_video_batch's filter (see profile_config's
    # _claim_filter): include-only for a group of types with their own report config, exclude-only
    # for the "all" group (every type on the defaults: config, including labels never mentioned in
    # profiles.yaml at all -- which an include-list could never enumerate).
    if object_types is not None:
        return f"AND {column} = ANY(%s)", [object_types]
    if exclude_object_types:
        return f"AND NOT ({column} = ANY(%s))", [exclude_object_types]
    return "", []


def get_report_activity(
    start: datetime, end: datetime, camera: str | None = None,
    object_types: list[str] | None = None, exclude_object_types: list[str] | None = None,
) -> dict:
    """Everything a scheduled report is written from, for one window: raw_events counts per object
    type (every ingested event, analyzed or not), and the AI-described sightings in chronological
    order. Window is half-open [start, end) on the event's start_ts so back-to-back windows
    (21:00-07:00 then 07:00-21:00) never count an event twice. camera=None means every camera."""
    camera_clause, camera_params = ("AND re.camera = %s", [camera]) if camera else ("", [])
    type_clause, type_params = _report_type_clause(object_types, exclude_object_types, "re.objects")
    counts = _execute(
        f"""
        SELECT re.objects AS object_type, count(*)::int AS count
        FROM yard_stats.raw_events re
        WHERE re.start_ts >= %s AND re.start_ts < %s {camera_clause} {type_clause}
        GROUP BY re.objects ORDER BY count DESC, re.objects
        """,
        [start, end, *camera_params, *type_params], fetch=True,
    )
    sightings = _execute(
        f"""
        SELECT re.start_ts, re.camera, s.object_label, s.description
        FROM yard_stats.sightings s
        JOIN yard_stats.raw_events re ON re.id = s.raw_event_id
        WHERE re.start_ts >= %s AND re.start_ts < %s
          AND s.description IS NOT NULL AND s.description <> ''
          {camera_clause} {type_clause}
        ORDER BY re.start_ts ASC, re.id ASC
        """,
        [start, end, *camera_params, *type_params], fetch=True,
    )
    return {"counts": counts, "sightings": sightings}


def claim_scheduled_report(
    group_key: str, schedule_name: str, camera: str,
    window_start: datetime, window_end: datetime, stale_minutes: int,
) -> dict | None:
    """Atomically claims one report window. Returns the row (status='processing') when the caller
    should generate/send it: a brand-new window, a 'retry', or a 'processing' row abandoned by a
    crashed worker for longer than stale_minutes. Returns None when the window is already done/
    skipped/failed or genuinely in flight -- the UNIQUE key makes this exactly-once across
    restarts and concurrent ticks, with no separate reap step."""
    rows = _execute(
        """
        INSERT INTO yard_stats.scheduled_reports
            (group_key, schedule_name, camera, window_start, window_end)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (group_key, schedule_name, camera, window_start) DO UPDATE
            SET status = 'processing', status_changed_at = now()
            WHERE yard_stats.scheduled_reports.status = 'retry'
               OR (yard_stats.scheduled_reports.status = 'processing'
                   AND yard_stats.scheduled_reports.status_changed_at
                       < now() - (%s * interval '1 minute'))
        RETURNING *
        """,
        (group_key, schedule_name, camera, window_start, window_end, stale_minutes),
        fetch=True,
    )
    return rows[0] if rows else None


def set_scheduled_report_text(report_id: int, report_text: str) -> None:
    # Saved before the Telegram send, so a send failure retries only the send, never re-runs the LLM.
    _execute(
        "UPDATE yard_stats.scheduled_reports SET report_text = %s WHERE id = %s",
        (report_text, report_id),
    )


def complete_scheduled_report(report_id: int, status: str, telegram_message_id: int | None = None) -> None:
    if status not in ("done", "skipped"):
        raise ValueError(f"Invalid terminal status: {status}")
    _execute(
        """
        UPDATE yard_stats.scheduled_reports
        SET status = %s, status_changed_at = now(), telegram_message_id = %s
        WHERE id = %s
        """,
        (status, telegram_message_id, report_id),
    )


def fail_scheduled_report(report_id: int, max_attempts: int) -> None:
    # Same retry-or-fail-with-cap CASE as every queue stage's own fail function.
    _execute(
        """
        UPDATE yard_stats.scheduled_reports
        SET attempt_count = attempt_count + 1,
            status = CASE WHEN attempt_count + 1 >= %s THEN 'failed' ELSE 'retry' END,
            status_changed_at = now()
        WHERE id = %s
        """,
        (max_attempts, report_id),
    )


def set_scheduled_report_input_info(report_id: int, input_info: str) -> None:
    _execute(
        "UPDATE yard_stats.scheduled_reports SET input_info = %s WHERE id = %s",
        (input_info, report_id),
    )


def scheduled_report_exists(group_key: str, schedule_name: str, camera: str, window_start: datetime) -> bool:
    rows = _execute(
        """
        SELECT 1 FROM yard_stats.scheduled_reports
        WHERE group_key = %s AND schedule_name = %s AND camera = %s AND window_start = %s
        """,
        (group_key, schedule_name, camera, window_start), fetch=True,
    )
    return bool(rows)


def _scheduled_reports_filter(start, end, camera, group_key, schedule_name, status) -> tuple[str, list]:
    clauses, params = [], []
    for sql, value in (("window_start >= %s", start), ("window_start < %s", end),
                       ("camera = %s", camera), ("group_key = %s", group_key),
                       ("schedule_name = %s", schedule_name), ("status = %s", status)):
        if value is not None and value != "":
            clauses.append(sql)
            params.append(value)
    return ("WHERE " + " AND ".join(clauses)) if clauses else "", params


def list_scheduled_reports(limit: int = 20, offset: int = 0, start: datetime | None = None,
                           end: datetime | None = None, camera: str | None = None,
                           group_key: str | None = None, schedule_name: str | None = None,
                           status: str | None = None) -> list[dict]:
    """Generated scheduled reports, newest window first. start/end filter on window_start."""
    where, params = _scheduled_reports_filter(start, end, camera, group_key, schedule_name, status)
    return _execute(
        f"""
        SELECT id, group_key, schedule_name, camera, window_start, window_end, status,
               attempt_count, report_text, telegram_message_id, created_at, status_changed_at,
               input_info
        FROM yard_stats.scheduled_reports
        {where}
        ORDER BY window_start DESC, id DESC LIMIT %s OFFSET %s
        """,
        (*params, limit, offset), fetch=True,
    )


def count_scheduled_reports(start: datetime | None = None, end: datetime | None = None,
                            camera: str | None = None, group_key: str | None = None,
                            schedule_name: str | None = None, status: str | None = None) -> int:
    where, params = _scheduled_reports_filter(start, end, camera, group_key, schedule_name, status)
    rows = _execute(f"SELECT count(*)::int AS n FROM yard_stats.scheduled_reports {where}",
                    tuple(params), fetch=True)
    return rows[0]["n"] if rows else 0


# ---- Hourly digests (hourly_summaries.py) ----

# One (camera, object type, UTC hour) bucket of raw_events, with how many have AI text and how many
# are still waiting on the AI stage. Hours are UTC-aligned; `date_trunc` on the UTC wall clock keeps
# that independent of the session timezone.
_HOUR_BUCKETS_SQL = """
    SELECT re.camera, re.objects AS object_type,
           date_trunc('hour', re.start_ts AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS hour_start,
           count(*)::int AS event_count,
           count(s.id)::int AS sighting_count,
           count(*) FILTER (
               WHERE re.ai_status IN ('new', 'processing', 'retry') AND re.objects = ANY(%(ai_types)s)
           )::int AS pending_ai
    FROM yard_stats.raw_events re
    LEFT JOIN yard_stats.sightings s
           ON s.raw_event_id = re.id AND s.description IS NOT NULL AND s.description <> ''
    WHERE re.start_ts >= %(since)s AND re.start_ts < %(until)s AND re.objects IS NOT NULL
          {camera_clause} {type_clause}
    GROUP BY 1, 2, 3
"""


def _hour_bucket_params(since, until, ai_types, camera, object_types, exclude_object_types):
    params = {"since": since, "until": until, "ai_types": list(ai_types or [])}
    camera_clause = ""
    if camera:
        camera_clause = "AND re.camera = %(camera)s"
        params["camera"] = camera
    type_clause = ""
    if object_types is not None:
        type_clause = "AND re.objects = ANY(%(types)s)"
        params["types"] = list(object_types)
    elif exclude_object_types:
        type_clause = "AND NOT (re.objects = ANY(%(types)s))"
        params["types"] = list(exclude_object_types)
    return camera_clause, type_clause, params


def get_hourly_candidates(
    since: datetime, closed_before: datetime, ai_types: list[str] | None,
    object_types: list[str] | None, exclude_object_types: list[str] | None,
    max_wait_minutes: float, stale_minutes: float, retry_wait_minutes: float, limit: int,
) -> list[dict]:
    """Closed hours (start_ts < closed_before) since `since` that need a digest: none yet, a
    retry whose wait has passed, a processing row abandoned for stale_minutes, or a finished one
    that now has more sightings than it was built from (a late AI analysis). An hour whose events
    are still waiting on the AI stage is held back until it is max_wait_minutes past its end, so a
    digest isn't written from half the descriptions. Newest hours first -- they're the ones an
    upcoming report needs."""
    camera_clause, type_clause, params = _hour_bucket_params(
        since, closed_before, ai_types, None, object_types, exclude_object_types)
    params.update(max_wait=max_wait_minutes, stale=stale_minutes, retry_wait=retry_wait_minutes, limit=limit)
    return _execute(
        f"""
        WITH buckets AS ({_HOUR_BUCKETS_SQL.format(camera_clause=camera_clause, type_clause=type_clause)})
        SELECT b.*, hs.id AS summary_id, hs.status AS summary_status
        FROM buckets b
        LEFT JOIN yard_stats.hourly_summaries hs
               ON hs.camera = b.camera AND hs.object_type = b.object_type AND hs.hour_start = b.hour_start
        WHERE (b.pending_ai = 0
               OR b.hour_start + interval '1 hour' < now() - (%(max_wait)s * interval '1 minute'))
          AND (hs.id IS NULL
               OR (hs.status = 'retry' AND hs.status_changed_at < now() - (%(retry_wait)s * interval '1 minute'))
               OR (hs.status = 'processing' AND hs.status_changed_at < now() - (%(stale)s * interval '1 minute'))
               OR (hs.status IN ('done', 'skipped') AND b.sighting_count > hs.sighting_count))
        ORDER BY b.hour_start DESC, b.camera, b.object_type
        LIMIT %(limit)s
        """,
        params, fetch=True,
    )


def claim_hourly_summary(camera: str, object_type: str, hour_start: datetime,
                         sighting_count: int, stale_minutes: float) -> dict | None:
    """Atomically claims one hour's digest -- same exactly-once INSERT ... ON CONFLICT shape as
    claim_scheduled_report, plus re-claiming a finished digest that has since gained sightings."""
    rows = _execute(
        """
        INSERT INTO yard_stats.hourly_summaries (camera, object_type, hour_start)
        VALUES (%s, %s, %s)
        ON CONFLICT (camera, object_type, hour_start) DO UPDATE
            SET status = 'processing', status_changed_at = now()
            WHERE yard_stats.hourly_summaries.status = 'retry'
               OR (yard_stats.hourly_summaries.status = 'processing'
                   AND yard_stats.hourly_summaries.status_changed_at < now() - (%s * interval '1 minute'))
               OR (yard_stats.hourly_summaries.status IN ('done', 'skipped')
                   AND yard_stats.hourly_summaries.sighting_count < %s)
        RETURNING *
        """,
        (camera, object_type, hour_start, stale_minutes, sighting_count),
        fetch=True,
    )
    return rows[0] if rows else None


def get_hour_activity(camera: str, object_type: str, hour_start: datetime) -> dict:
    """The raw material for one hour's digest: the event count and every AI-described sighting,
    with each event's duration (a parked car's re-detection lasts far longer than a drive-by)."""
    count = _execute(
        """
        SELECT count(*)::int AS n FROM yard_stats.raw_events
        WHERE camera = %s AND objects = %s
          AND start_ts >= %s AND start_ts < %s + interval '1 hour'
        """,
        (camera, object_type, hour_start, hour_start), fetch=True,
    )[0]["n"]
    sightings = _execute(
        """
        SELECT re.start_ts, re.end_ts, re.visit_id, s.description
        FROM yard_stats.sightings s
        JOIN yard_stats.raw_events re ON re.id = s.raw_event_id
        WHERE re.camera = %s AND re.objects = %s
          AND re.start_ts >= %s AND re.start_ts < %s + interval '1 hour'
          AND s.description IS NOT NULL AND s.description <> ''
        ORDER BY re.start_ts, re.id
        """,
        (camera, object_type, hour_start, hour_start), fetch=True,
    )
    return {"event_count": count, "sightings": sightings}


def get_hourly_summary_text(camera: str, object_type: str, hour_start: datetime) -> str | None:
    rows = _execute(
        """
        SELECT summary FROM yard_stats.hourly_summaries
        WHERE camera = %s AND object_type = %s AND hour_start = %s AND status = 'done'
        """,
        (camera, object_type, hour_start), fetch=True,
    )
    return rows[0]["summary"] if rows else None


def complete_hourly_summary(summary_id: int, status: str, summary: str | None,
                            event_count: int, sighting_count: int) -> None:
    if status not in ("done", "skipped"):
        raise ValueError(f"Invalid terminal status: {status}")
    _execute(
        """
        UPDATE yard_stats.hourly_summaries
        SET status = %s, status_changed_at = now(), summary = %s,
            event_count = %s, sighting_count = %s, attempt_count = 0
        WHERE id = %s
        """,
        (status, summary, event_count, sighting_count, summary_id),
    )


def fail_hourly_summary(summary_id: int, max_attempts: int) -> None:
    _execute(
        """
        UPDATE yard_stats.hourly_summaries
        SET attempt_count = attempt_count + 1,
            status = CASE WHEN attempt_count + 1 >= %s THEN 'failed' ELSE 'retry' END,
            status_changed_at = now()
        WHERE id = %s
        """,
        (max_attempts, summary_id),
    )


def get_hourly_summaries_for_window(
    start: datetime, end: datetime, camera: str | None,
    object_types: list[str] | None, exclude_object_types: list[str] | None,
) -> list[dict]:
    """Finished digests (done, or skipped = the hour had events but no AI text) for every hour
    lying entirely inside [start, end) -- what a report is built from."""
    params: list = [start, end]
    camera_clause = ""
    if camera:
        camera_clause = "AND camera = %s"
        params.append(camera)
    type_clause, type_params = _report_type_clause(object_types, exclude_object_types, "object_type")
    params.extend(type_params)
    return _execute(
        f"""
        SELECT id, camera, object_type, hour_start, status, event_count, sighting_count, summary
        FROM yard_stats.hourly_summaries
        WHERE status IN ('done', 'skipped')
          AND hour_start >= %s AND hour_start + interval '1 hour' <= %s
          {camera_clause} {type_clause}
        ORDER BY hour_start, camera, object_type
        """,
        params, fetch=True,
    )


def get_hourly_coverage(since: datetime, until: datetime, camera: str | None,
                        ai_types: list[str] | None) -> list[dict]:
    """Every (camera, type, hour) since `since` that has events or a stored digest, with the
    digest's state -- backs the admin page's coverage grid."""
    camera_clause, type_clause, params = _hour_bucket_params(since, until, ai_types, camera, None, None)
    hs_camera_clause = "AND hs.camera = %(camera)s" if camera else ""
    return _execute(
        f"""
        WITH buckets AS ({_HOUR_BUCKETS_SQL.format(camera_clause=camera_clause, type_clause=type_clause)}),
        stored AS (
            SELECT * FROM yard_stats.hourly_summaries hs
            WHERE hs.hour_start >= %(since)s AND hs.hour_start < %(until)s {hs_camera_clause}
        )
        SELECT coalesce(b.camera, st.camera) AS camera,
               coalesce(b.object_type, st.object_type) AS object_type,
               coalesce(b.hour_start, st.hour_start) AS hour_start,
               coalesce(b.event_count, st.event_count) AS event_count,
               coalesce(b.sighting_count, 0) AS sighting_count,
               coalesce(b.pending_ai, 0) AS pending_ai,
               st.id AS summary_id, st.status AS summary_status,
               st.sighting_count AS summarized_count, st.attempt_count,
               st.status_changed_at
        FROM buckets b
        FULL JOIN stored st
               ON st.camera = b.camera AND st.object_type = b.object_type AND st.hour_start = b.hour_start
        ORDER BY 1, 2, 3
        """,
        params, fetch=True,
    )


def get_hourly_summary(summary_id: int) -> dict | None:
    rows = _execute(
        "SELECT * FROM yard_stats.hourly_summaries WHERE id = %s", (summary_id,), fetch=True,
    )
    return rows[0] if rows else None


def regenerate_hourly_summary(summary_id: int) -> bool:
    """Queues a stored digest to be rebuilt on the next tick (admin "Regenerate")."""
    rows = _execute(
        """
        UPDATE yard_stats.hourly_summaries
        SET status = 'retry', attempt_count = 0, status_changed_at = now() - interval '1 day'
        WHERE id = %s RETURNING id
        """,
        (summary_id,), fetch=True,
    )
    return bool(rows)


def count_missing_hourly(start: datetime, end: datetime, camera: str | None,
                         object_types: list[str] | None, exclude_object_types: list[str] | None) -> int:
    """Hours lying entirely inside [start, end) that have AI-described sightings but no finished
    digest yet -- a scheduled report briefly waits for these before falling back to raw lines."""
    camera_clause, type_clause, params = _hour_bucket_params(
        start, end, [], camera, object_types, exclude_object_types)
    rows = _execute(
        f"""
        WITH buckets AS ({_HOUR_BUCKETS_SQL.format(camera_clause=camera_clause, type_clause=type_clause)})
        SELECT count(*)::int AS n
        FROM buckets b
        LEFT JOIN yard_stats.hourly_summaries hs
               ON hs.camera = b.camera AND hs.object_type = b.object_type AND hs.hour_start = b.hour_start
              AND hs.status IN ('done', 'skipped')
        WHERE b.sighting_count > 0 AND hs.id IS NULL
          AND b.hour_start + interval '1 hour' <= %(until)s
        """,
        params, fetch=True,
    )
    return rows[0]["n"]


# ---- profiles.yaml versions (profile_store.py, the admin page's Profile tab) ----

def insert_profile_version(content: str, sha256: str, note: str | None, keep: int) -> int:
    """Stores one previous profiles.yaml, then prunes to the newest `keep` versions. Skips the
    insert when the newest stored version already has this exact content (saving twice in a row
    would otherwise fill the history with duplicates)."""
    rows = _execute(
        "SELECT id, sha256 FROM yard_stats.profile_versions ORDER BY id DESC LIMIT 1", fetch=True,
    )
    if rows and rows[0]["sha256"] == sha256:
        return rows[0]["id"]
    new_id = _execute(
        "INSERT INTO yard_stats.profile_versions (content, sha256, note) VALUES (%s, %s, %s) RETURNING id",
        (content, sha256, note), fetch=True,
    )[0]["id"]
    _execute(
        """DELETE FROM yard_stats.profile_versions WHERE id NOT IN (
               SELECT id FROM yard_stats.profile_versions ORDER BY id DESC LIMIT %s)""",
        (max(1, keep),),
    )
    return new_id


def list_profile_versions() -> list[dict]:
    return _execute(
        """SELECT id, sha256, note, created_at, length(content) AS size,
                  array_length(string_to_array(content, E'\\n'), 1) AS lines
           FROM yard_stats.profile_versions ORDER BY id DESC""",
        fetch=True,
    )


def get_profile_version(version_id: int) -> dict | None:
    rows = _execute(
        "SELECT id, sha256, note, created_at, content FROM yard_stats.profile_versions WHERE id = %s",
        (version_id,), fetch=True,
    )
    return rows[0] if rows else None


def expire_old_video_backlog(table: str, max_age_hours: float | None) -> int:
    """Marks video rows still waiting ('new'/'retry') that are older than video_max_age_hours as
    'skipped'. The claim functions never hand such a row out again (their max-age clause), so
    without this it would sit as waiting forever -- e.g. a batch requeued after a Frigate outage
    whose clips have since rolled out of Frigate's recordings. Returns how many were expired."""
    if max_age_hours is None:
        return 0
    sql_table = {"raw_events": "yard_stats.raw_events", "visits": "yard_stats.visits"}[table]
    rows = _execute(
        f"""UPDATE {sql_table} SET video_status = 'skipped', video_status_changed_at = now()
            WHERE video_status IN ('new', 'retry')
              AND start_ts < now() - (%s * interval '1 hour')
            RETURNING id""",
        (max_age_hours,), fetch=True,
    )
    return len(rows)


# ---- Queue manager (admin Queue tab): filtered preview + bulk retry/skip ----

# Statuses the queue manager may select. 'processing' is left to the stale reaper (a row in
# flight must not be pulled out from under its worker) and 'done' is never redone from here (it
# would e.g. write a second sighting for the same event).
QUEUE_MANAGER_STATUSES = ("new", "retry", "failed", "skipped")


def _queue_filter(table, stage, statuses, older_than_minutes=None, newer_than_minutes=None,
                  camera=None, object_type=None):
    target = _REQUEUE_TARGETS.get((table, stage))
    if target is None:
        raise ValueError(f"Unknown table/stage combination: {table}/{stage}")
    statuses = [s for s in (statuses or []) if s in QUEUE_MANAGER_STATUSES]
    if not statuses:
        raise ValueError(f"choose at least one status out of {', '.join(QUEUE_MANAGER_STATUSES)}")
    sql_table, status_col, attempt_col, changed_col = target
    where = [f"t.{status_col} = ANY(%s)"]
    params: list = [statuses]
    # Age is the EVENT's age (start_ts), the same clock video_max_age_hours/ai_stage_max_age_hours
    # use, so "older than 1 h" here means the same thing as in profiles.yaml.
    if older_than_minutes is not None:
        where.append("t.start_ts < now() - (%s * interval '1 minute')")
        params.append(older_than_minutes)
    if newer_than_minutes is not None:
        where.append("t.start_ts >= now() - (%s * interval '1 minute')")
        params.append(newer_than_minutes)
    camera_col = "camera" if table == "raw_events" else "cameras"
    if camera:
        where.append(f"t.{camera_col} = %s")
        params.append(camera)
    if object_type:
        # visits.objects is comma-joined (a visit can group several types)
        where.append("t.objects = %s" if table == "raw_events"
                     else "%s = ANY(string_to_array(replace(t.objects, ' ', ''), ','))")
        params.append(object_type)
    return sql_table, status_col, attempt_col, changed_col, camera_col, " AND ".join(where), params


def queue_preview(table, stage, statuses, older_than_minutes=None, newer_than_minutes=None,
                  camera=None, object_type=None, sample_size: int = 8) -> dict:
    sql_table, status_col, attempt_col, changed_col, camera_col, where, params = _queue_filter(
        table, stage, statuses, older_than_minutes, newer_than_minutes, camera, object_type)
    summary = _execute(
        f"SELECT count(*) AS count, min(t.start_ts) AS oldest, max(t.start_ts) AS newest "
        f"FROM {sql_table} t WHERE {where}", params, fetch=True)[0]

    def group(col):
        return _execute(
            f"SELECT {col} AS key, count(*) AS count FROM {sql_table} t WHERE {where} "
            f"GROUP BY 1 ORDER BY 2 DESC LIMIT 12", params, fetch=True)

    sample = _execute(
        f"""SELECT t.id, t.{camera_col} AS camera, t.objects, t.start_ts, t.{status_col} AS status,
                   t.{attempt_col} AS attempts, t.{changed_col} AS changed_at
            FROM {sql_table} t WHERE {where} ORDER BY t.start_ts DESC LIMIT %s""",
        params + [sample_size], fetch=True)
    return {
        **summary,
        "by_status": group(f"t.{status_col}"),
        "by_camera": group(f"t.{camera_col}"),
        "by_object": group("t.objects"),
        "sample": sample,
    }


def queue_count_older_than(table, stage, statuses, hours, older_than_minutes=None, newer_than_minutes=None,
                           camera=None, object_type=None) -> int:
    """How many of the selected rows are older than `hours` (a stage's max-age cutoff)."""
    sql_table, *_rest, where, params = _queue_filter(
        table, stage, statuses, older_than_minutes, newer_than_minutes, camera, object_type)
    return _execute(
        f"SELECT count(*) AS n FROM {sql_table} t WHERE {where} "
        f"AND t.start_ts < now() - (%s * interval '1 hour')", params + [hours], fetch=True)[0]["n"]


def queue_apply(action, table, stage, statuses, older_than_minutes=None, newer_than_minutes=None,
                camera=None, object_type=None) -> int:
    """'retry': back to 'retry' with a fresh attempt count (picked up on the next poll).
    'skip': 'skipped' -- terminal, never processed, row kept. Returns the number of rows changed."""
    sql_table, status_col, attempt_col, changed_col, _cam, where, params = _queue_filter(
        table, stage, statuses, older_than_minutes, newer_than_minutes, camera, object_type)
    if action == "retry":
        set_sql = f"{status_col} = 'retry', {attempt_col} = 0, {changed_col} = now()"
    elif action == "skip":
        set_sql = f"{status_col} = 'skipped', {changed_col} = now()"
    else:
        raise ValueError("action must be 'retry' or 'skip'")
    rows = _execute(f"UPDATE {sql_table} t SET {set_sql} WHERE {where} RETURNING 1", params, fetch=True)
    return len(rows)

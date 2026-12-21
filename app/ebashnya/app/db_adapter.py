#!/usr/bin/env python3
"""Database adapter for Emberspire mini app.
Provides a SQLite-like interface but uses PostgreSQL with 'app_' prefixed tables.
This allows the mini app to share the same database as the main bot without conflicts.
"""

import os
import psycopg2
import psycopg2.extras
import psycopg2.extensions
import threading
import logging
from contextlib import contextmanager

log = logging.getLogger("emberspire.db")

_Q_CACHE = {}   # v384: (query text, has params) -> translated text


class _ThreadConnection:
    """A PostgreSQL connection that closes itself when its thread ends.

    psycopg2 connections and their cursors refer to each other, so a connection left behind in a
    finished thread's threading.local is only reclaimed by the cyclic garbage collector. Under load
    that collector cannot keep up, connections pile up, and PostgreSQL answers new ones with
    «FATAL: sorry, too many clients already». Keeping the connection inside this tiny wrapper (which
    has no reference cycles) makes the close run the moment the thread's local data is dropped.
    """
    __slots__ = ("conn",)

    def __init__(self, conn):
        self.conn = conn

    def __del__(self):
        try:
            self.conn.close()
        except Exception:
            pass


class PostgreSQLAdapter:
    """
    Adapter that provides SQLite-like interface for PostgreSQL.
    All table names are automatically prefixed with 'app_' to avoid conflicts.
    """
    
    def __init__(self):
        self.connection_params = {
            'host': os.environ.get('DB_HOST', 'localhost'),
            'port': int(os.environ.get('DB_PORT', '5432')),
            'database': os.environ.get('DB_NAME', 'nemesis_game'),
            'user': os.environ.get('DB_USER', 'postgres'),
            'password': os.environ.get('DB_PASSWORD', ''),
            # v390: no statement waits for a row lock forever, no query runs for minutes, and a connection left «idle in
            # transaction» is ended by PostgreSQL itself after 10 minutes — a stuck transaction can no longer freeze the game.
            'options': os.environ.get('DB_PG_OPTIONS', '-c lock_timeout=15000 -c statement_timeout=60000 -c idle_in_transaction_session_timeout=600000'),
        }
        self._local = threading.local()
        self._lock = threading.Lock()
        log.info(f"PostgreSQL adapter initialized: {self.connection_params['host']}:{self.connection_params['port']}/{self.connection_params['database']}")
    
    def _get_connection(self):
        """Get or create the connection of this thread (kept until the thread dies)."""
        holder = getattr(self._local, 'holder', None)
        if holder is None or holder.conn.closed:
            conn = psycopg2.connect(**self.connection_params)
            conn.autocommit = False  # Manual transaction control
            holder = _ThreadConnection(conn)   # closes the connection the moment the thread ends
            self._local.holder = holder
        return holder.conn
    
    def _prefix_table(self, query):
        """Add 'app_' prefix to table names in CREATE/INSERT/UPDATE/DELETE/SELECT statements."""
        # Handle PRAGMA table_info - convert to PostgreSQL
        if query.strip().startswith('PRAGMA table_info('):
            # Extract table name from PRAGMA table_info(table_name)
            import re
            match = re.match(r'PRAGMA table_info\((\w+)\)', query.strip())
            if match:
                table_name = match.group(1)
                prefixed_table = f'app_{table_name}'
                # Simple PostgreSQL query - just return column names
                pg_query = f"""
                    SELECT 
                        ordinal_position - 1 as cid,
                        column_name as name,
                        data_type as type,
                        CASE WHEN is_nullable = 'NO' THEN 1 ELSE 0 END as notnull,
                        column_default as dflt_value,
                        0 as pk
                    FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = '{prefixed_table}'
                    ORDER BY ordinal_position
                """
                return pg_query
        
        # PRAGMA journal_mode / synchronous are SQLite tuning knobs with no PostgreSQL equivalent
        if query.strip().upper().startswith(('PRAGMA JOURNAL_MODE', 'PRAGMA SYNCHRONOUS')):
            return "SELECT 1"

        # This is a simple approach - for production, consider using proper SQL parsing
        # Common table names from the original SQLite schema
        tables = [
            'players', 'act', 'fight_log', 'ref_hits', 'raids', 'raid_hits',
            'saves', 'raid_events', 'raid_tries_c', 'raid_tries_chat', 'raid_stats', 'raid_chats',
            'kv', 'raid_tries', 'duels', 'quests', 'star_ledger', 'gr_lobby', 
            'nft_drops', 'activity', 'gr_claims', 'sessions', 'ghost_offers', 'quest_claims',
            'duel_paid', 'ac_flags', 'ac_state', 'star_pay',
            'partners', 'partner_refs', 'partner_pays',   # v238 partner program
            'mb_games', 'mb_players', 'mb_msgs', 'mb_seen', 'mb_chats',   # v264 «Массовая бойня»
            'wb_lobby', 'wb_claims', 'clans', 'clan_members', 'clan_apps'   # v288 world boss, clans (v289 applications)
        ]
        
        # A table may end the statement ("SELECT COUNT(*) FROM saves"): the trailing separator makes the
        # "FROM table " / "DELETE FROM table " patterns below match there too, so it is prefixed as well.
        result = query + " "
        for table in tables:
            # Replace table names with app_ prefix
            # Handle various SQL contexts including CREATE INDEX
            replacements = [
                (f'FROM {table} ', f'FROM app_{table} '),
                (f'FROM {table}\n', f'FROM app_{table}\n'),
                (f'JOIN {table} ', f'JOIN app_{table} '),
                (f'INTO {table} ', f'INTO app_{table} '),
                (f'INTO {table}(', f'INTO app_{table}('),
                (f'UPDATE {table} ', f'UPDATE app_{table} '),
                (f'TABLE {table} ', f'TABLE app_{table} '),
                (f'TABLE {table}(', f'TABLE app_{table}('),
                (f'ON {table}(', f'ON app_{table}('),  # CREATE INDEX ON table(column)
            ]
            for old, new in replacements:
                result = result.replace(old, new)
        
        # v238: the partner tables are created by server.py itself (no TS migration): prefix their CREATE TABLE IF NOT EXISTS too.
        # Only these — the other tables come from the bot's migrations and must not be touched.
        for table in ('partners', 'partner_refs', 'partner_pays', 'mb_games', 'mb_players', 'mb_msgs', 'mb_seen', 'mb_chats', 'wb_lobby', 'wb_claims', 'clans', 'clan_members', 'clan_apps'):
            result = result.replace(f'EXISTS {table}(', f'EXISTS app_{table}(')

        # Convert SQLite syntax to PostgreSQL
        # REAL -> DOUBLE PRECISION or TIMESTAMP
        result = result.replace('REAL DEFAULT 0', 'DOUBLE PRECISION DEFAULT 0')
        result = result.replace('REAL', 'TIMESTAMP')
        
        # SQLite scalar MAX(a, b) / MIN(a, b) -> PostgreSQL GREATEST / LEAST
        import re
        result = re.sub(r'\bMAX\s*\(\s*([^(),]+?)\s*,\s*([^()]+?)\s*\)', r'GREATEST(\1, \2)', result, flags=re.IGNORECASE)
        result = re.sub(r'\bMIN\s*\(\s*([^(),]+?)\s*,\s*([^()]+?)\s*\)', r'LEAST(\1, \2)', result, flags=re.IGNORECASE)

        # Qualified column references (table.column) must be prefixed too. PostgreSQL
        # requires the existing row in ON CONFLICT ... DO UPDATE SET to be named by the
        # table ("dmg=raid_hits.dmg+excluded.dmg"); the bare name is ambiguous. The
        # lookbehind keeps identifiers that merely end with a table name untouched
        # (e.g. "contact." stays, "app_raid_hits." is not prefixed twice).
        for table in tables:
            result = re.sub(rf'(?<![A-Za-z0-9_]){table}\.', f'app_{table}.', result)

        # AUTOINCREMENT -> SERIAL (PostgreSQL auto-increment)
        result = result.replace('INTEGER PRIMARY KEY AUTOINCREMENT', 'SERIAL PRIMARY KEY')
        result = result.replace('AUTOINCREMENT', '')
        
        # INSERT OR IGNORE -> INSERT ... ON CONFLICT DO NOTHING (PostgreSQL)
        if 'INSERT OR IGNORE INTO' in result:
            import re
            # Extract table name and first column (assumed to be primary key)
            match = re.search(r'INSERT OR IGNORE INTO\s+(\w+)\s*\(([^)]+)\)', result, re.IGNORECASE)
            if match:
                table_name = match.group(1)
                columns = [c.strip() for c in match.group(2).split(',')]
                
                # Special handling for tables with composite primary keys
                # Note: table names will already have app_ prefix when this runs
                composite_keys = {
                    'app_act': ['day', 'uid'],
                    'app_activity': ['day', 'uid'],
                    'app_ref_hits': ['inviter', 'visitor', 'day'],
                    'app_raid_hits': ['ci', 'week', 'uid'],
                    'app_raid_tries_c': ['uid', 'ci', 'day'],
                    'app_raid_tries_chat': ['uid', 'ci', 'day'],
                    'app_raid_tries': ['uid', 'day'],
                    'app_raid_stats': ['uid', 'ci'],
                    'app_quests': ['uid', 'day', 'quest_id'],
                    'app_gr_claims': ['uid', 'day', 'b'],
                    'app_wb_claims': ['uid', 'day'],
                    'app_clan_members': ['uid'],
                    'app_quest_claims': ['uid', 'qid', 'period'],
                    'app_duel_paid': ['uid', 'day'],
                    'app_ghost_offers': ['uid', 'gid'],
                    # v455: the ad tables are created by server.py without the app_ prefix; their key is (tag, uid) —
                    # «ON CONFLICT (tag)» made PostgreSQL refuse every visit, so no ad link was ever counted
                    'ad_hits': ['tag', 'uid'],
                    'app_ad_hits': ['tag', 'uid'],
                }
                
                # Check if this table has a composite key
                pk_cols = composite_keys.get(table_name)
                if pk_cols:
                    # Use composite key
                    pk_clause = ', '.join(pk_cols)
                else:
                    # Use first column as primary key
                    pk_clause = columns[0]
                
                result = result.replace('INSERT OR IGNORE INTO', 'INSERT INTO')
                # Add ON CONFLICT DO NOTHING at the end
                result = re.sub(r'(\))\s*$', f'\\1 ON CONFLICT ({pk_clause}) DO NOTHING', result)
        
        # INSERT OR REPLACE -> INSERT ... ON CONFLICT DO UPDATE (PostgreSQL upsert)
        # Simple replacement for common pattern: INSERT OR REPLACE INTO kv(k, v) VALUES
        if 'INSERT OR REPLACE INTO' in result:
            import re
            # Pattern: INSERT OR REPLACE INTO table(col1, col2) VALUES
            match = re.search(r'INSERT OR REPLACE INTO\s+(\w+)\s*\(([^)]+)\)', result, re.IGNORECASE)
            if match:
                table_name = match.group(1)
                columns = [c.strip() for c in match.group(2).split(',')]
                composite_keys = {
                    'app_act': ['day', 'uid'],
                    'app_activity': ['day', 'uid'],
                    'app_ref_hits': ['inviter', 'visitor', 'day'],
                    'app_raid_hits': ['ci', 'week', 'uid'],
                    'app_raid_tries_c': ['uid', 'ci', 'day'],
                    'app_raid_tries_chat': ['uid', 'ci', 'day'],
                    'app_raid_tries': ['uid', 'day'],
                    'app_raid_stats': ['uid', 'ci'],
                    'app_quests': ['uid', 'day', 'quest_id'],
                    'app_gr_claims': ['uid', 'day', 'b'],
                    'app_wb_claims': ['uid', 'day'],
                    'app_clan_members': ['uid'],
                    'app_quest_claims': ['uid', 'qid', 'period'],
                    'app_duel_paid': ['uid', 'day'],
                    'app_ghost_offers': ['uid', 'gid'],
                }
                pk_cols = composite_keys.get(table_name)
                if pk_cols:
                    pk_clause = ', '.join(pk_cols)
                    update_cols = ', '.join([f"{col} = EXCLUDED.{col}" for col in columns if col not in pk_cols])
                else:
                    pk_clause = columns[0]
                    update_cols = ', '.join([f"{col} = EXCLUDED.{col}" for col in columns[1:]])
                result = result.replace('INSERT OR REPLACE INTO', 'INSERT INTO')
                if update_cols:
                    result = re.sub(r'(\))\s*$', f'\\1 ON CONFLICT ({pk_clause}) DO UPDATE SET {update_cols}', result)
                else:
                    result = re.sub(r'(\))\s*$', f'\\1 ON CONFLICT ({pk_clause}) DO NOTHING', result)
        
        return result
    
    def _translate(self, query, params):
        """SQLite text -> PostgreSQL text (depends only on the text and on whether parameters are passed)."""
        # Add table prefix
        prefixed_query = self._prefix_table(query)
        
        # Convert ? placeholders to %s for PostgreSQL. psycopg2 %-formats a statement only when
        # parameters are passed, and then every literal «%» has to be doubled: a LIKE pattern such as
        # 'gift-to:%' is otherwise read as a placeholder and raises «tuple index out of range».
        if params:
            pg_query = prefixed_query.replace('%', '%%').replace('?', '%s')
        else:
            pg_query = prefixed_query.replace('?', '%s')
        
        # Convert unix timestamp params to PostgreSQL timestamp
        # Check if query has timestamp columns
        if params:
            import re
            # Find all %s placeholders and their positions
            # These columns remain as TIMESTAMP and need to_timestamp() wrapping:
            # - first_seen, updated, seen, rest_at, reminded, wipe_at, reached (app_players)
            # These will be converted to DOUBLE PRECISION by migration 046:
            # - killed (app_raids), ends (app_raid_events), created/fought/done_at (app_duels)
            # - last (app_raid_tries*), created/done_at (app_gr_lobby)
            # Until migration 046 runs, we need to handle both TIMESTAMP and DOUBLE PRECISION
            timestamp_cols = ['first_seen', 'updated', 'seen', 'rest_at', 'reminded', 'wipe_at', 'reached']
            
            # Columns that might be TIMESTAMP (before migration 046) or DOUBLE PRECISION (after)
            # We need to handle comparisons with unix timestamps for these
            maybe_timestamp_cols = ['killed', 'ends', 'created', 'fought', 'done_at', 'last']
            
            # Check if any timestamp column is in the query
            has_timestamp = any(col in pg_query for col in timestamp_cols)
            
            # Special check for 'ts' column - only wrap in to_timestamp() for specific tables
            # All tables now use BIGINT for ts (after migration 046)
            # So we should NOT wrap ts in to_timestamp() anymore
            has_timestamp_ts = False  # Disabled - all ts columns are now BIGINT
            
            if has_timestamp or has_timestamp_ts:
                # Convert numeric params that look like unix timestamps to to_timestamp()
                converted_params = []
                for p in params:
                    if isinstance(p, (int, float)) and p > 1000000000:  # Unix timestamp
                        # Keep as number, we'll use to_timestamp() in query
                        converted_params.append(p)
                    else:
                        converted_params.append(p)
                params = tuple(converted_params)
                
                # Replace VALUES(%s, %s, ...) to wrap timestamp params with to_timestamp()
                # For INSERT queries with timestamp columns
                if 'INSERT INTO' in pg_query:
                    # Find column names in INSERT
                    insert_match = re.search(r'INSERT INTO\s+\w+\s*\(([^)]+)\)', pg_query, re.IGNORECASE)
                    if insert_match:
                        columns = [c.strip() for c in insert_match.group(1).split(',')]
                        # Build new VALUES clause with to_timestamp() for timestamp columns
                        values_match = re.search(r'VALUES\s*\(([^)]+)\)', pg_query, re.IGNORECASE)
                        if values_match:
                            placeholders = values_match.group(1).split(',')
                            new_placeholders = []
                            for i, col in enumerate(columns):
                                if i < len(placeholders):
                                    placeholder = placeholders[i].strip()
                                    if col in timestamp_cols and placeholder == '%s':
                                        new_placeholders.append('to_timestamp(%s)')
                                    else:
                                        new_placeholders.append(placeholder)
                            new_values = 'VALUES(' + ', '.join(new_placeholders) + ')'
                            pg_query = re.sub(r'VALUES\s*\([^)]+\)', new_values, pg_query, flags=re.IGNORECASE)
                
                # For UPDATE queries  
                if 'UPDATE' in pg_query:
                    for col in timestamp_cols:
                        # Replace: column = %s with: column = to_timestamp(%s)
                        pg_query = re.sub(f'{col}\s*=\s*%s', f'{col} = to_timestamp(%s)', pg_query)
                        # Replace: COALESCE(%s, column) with: COALESCE(to_timestamp(%s), column)
                        # Use DOTALL flag to match across newlines
                        pg_query = re.sub(f'COALESCE\s*\(\s*%s\s*,\s*{col}\s*\)', f'COALESCE(to_timestamp(%s), {col})', pg_query, flags=re.DOTALL)
                
                # For comparison operators in WHERE - handle both timestamp_cols and maybe_timestamp_cols
                all_time_cols = timestamp_cols + maybe_timestamp_cols
                for col in all_time_cols:
                    # Replace: column < %s with: column < to_timestamp(%s)
                    pg_query = re.sub(f'{col}\s*(<|>|<=|>=|=)\s*%s', f'{col} \\1 to_timestamp(%s)', pg_query)
        return pg_query
    
    def execute(self, query, params=None):
        """Execute a query with automatic table prefixing."""
        conn = self._get_connection()
        cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        
        # v384: the same few hundred statements come again and again, so each is translated once and remembered
        _ck = (query, bool(params))
        pg_query = _Q_CACHE.get(_ck)
        if pg_query is None:
            pg_query = self._translate(query, params)
            if len(_Q_CACHE) > 5000:
                _Q_CACHE.clear()
            _Q_CACHE[_ck] = pg_query
        
        try:
            if params:
                cursor.execute(pg_query, params)
            else:
                cursor.execute(pg_query)
            return PostgreSQLCursor(cursor, conn)
        except psycopg2.errors.UndefinedTable as e:
            # Table doesn't exist yet - return empty result for PRAGMA queries
            conn.rollback()
            log.info(f"Table doesn't exist yet (expected on first run): {e}")
            # Return empty cursor for PRAGMA table_info when table doesn't exist
            return PostgreSQLCursor(cursor, conn)
        except psycopg2.errors.DuplicateColumn as e:
            # Column already exists - rollback and continue
            conn.rollback()
            log.info(f"Column already exists (expected): {e}")
            return PostgreSQLCursor(cursor, conn)
        except psycopg2.errors.DuplicateTable as e:
            # Table already exists - rollback and continue
            conn.rollback()
            log.info(f"Table already exists (expected): {e}")
            return PostgreSQLCursor(cursor, conn)
        except Exception as e:
            conn.rollback()
            log.error(f"Query failed: {pg_query[:200]}")
            log.error(f"Params: {params}")
            log.error(f"Error: {e}")
            raise
    
    def executemany(self, query, params_list):
        """Execute a query multiple times with different parameters."""
        conn = self._get_connection()
        cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        
        # Add table prefix
        prefixed_query = self._prefix_table(query)
        
        # Convert ? placeholders to %s for PostgreSQL. executemany always binds parameters, so a
        # literal «%» in the statement (a LIKE pattern) has to be doubled for psycopg2.
        pg_query = prefixed_query.replace('%', '%%').replace('?', '%s')
        
        try:
            cursor.executemany(pg_query, params_list)
            conn.commit()
            return PostgreSQLCursor(cursor, conn)
        except Exception as e:
            conn.rollback()
            log.error(f"Executemany failed: {pg_query[:200]}")
            log.error(f"Error: {e}")
            raise
    
    def executescript(self, script):
        """Execute multiple SQL statements (SQLite compatibility)."""
        conn = self._get_connection()
        cursor = conn.cursor()
        try:
            # Split script by semicolons and execute each statement
            statements = [s.strip() for s in script.split(';') if s.strip()]
            for statement in statements:
                cursor.execute(statement)
            conn.commit()
        except Exception as e:
            conn.rollback()
            log.error(f"Executescript failed: {e}")
            raise
    
    def cursor(self):
        """Return a cursor object (SQLite compatibility)."""
        conn = self._get_connection()
        cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        return PostgreSQLCursor(cursor, conn)
    
    @property
    def row_factory(self):
        """SQLite row_factory compatibility (ignored)."""
        return None
    
    @row_factory.setter
    def row_factory(self, factory):
        """SQLite row_factory compatibility (ignored)."""
        pass
    
    def end_request(self):
        """v390: called after every HTTP request on this thread. A plain SELECT opens a transaction (autocommit is off) and nothing
        ended it, so pooled worker threads kept their connections «idle in transaction» — holding snapshots and, after a forgotten
        write, row locks that made other requests wait. Whatever the request left open is committed here (or rolled back if it failed)."""
        holder = getattr(self._local, 'holder', None)
        if holder is None or holder.conn.closed:
            return
        conn = holder.conn
        try:
            st = conn.info.transaction_status
        except Exception:
            return
        if st == psycopg2.extensions.TRANSACTION_STATUS_IDLE:
            return
        try:
            if st == psycopg2.extensions.TRANSACTION_STATUS_INERROR:
                conn.rollback()
            else:
                conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass

    def ensure_id_defaults(self):
        """v445: give every app_* table's «id» column a counter if it has none. A table made by an older schema had
        «id INTEGER PRIMARY KEY» without SERIAL: every INSERT that leaves id out (the NFT prizes: nft_drops) failed with
        «null value in column id». Safe to run at every start: tables that already count are left alone."""
        conn = self._get_connection()
        fixed = []
        try:
            cur = conn.cursor()
            cur.execute("""SELECT table_name FROM information_schema.columns
                           WHERE table_schema='public' AND table_name LIKE 'app\\_%%' AND column_name='id'
                             AND column_default IS NULL AND data_type IN ('integer','bigint','smallint','numeric','real','double precision')""")
            for (t,) in cur.fetchall():
                seq = f"{t}_id_seq"
                cur.execute(f'CREATE SEQUENCE IF NOT EXISTS "{seq}"')
                cur.execute(f'ALTER TABLE "{t}" ALTER COLUMN id SET DEFAULT nextval(\'"{seq}"\')')
                cur.execute(f'ALTER SEQUENCE "{seq}" OWNED BY "{t}".id')
                cur.execute(f'SELECT setval(\'"{seq}"\', COALESCE((SELECT MAX(id) FROM "{t}"), 0) + 1, false)')
                fixed.append(t)
            conn.commit()
        except Exception as e:
            conn.rollback()
            log.error(f"ensure_id_defaults failed: {e}")
        if fixed:
            log.warning(f"id counters added to: {', '.join(fixed)}")
        return fixed

    def commit(self):
        """Commit the current transaction."""
        conn = self._get_connection()
        conn.commit()
    
    def rollback(self):
        """Rollback the current transaction."""
        conn = self._get_connection()
        conn.rollback()
    
    def close(self):
        """Close this thread's connection (it is reopened on the next query)."""
        holder = getattr(self._local, 'holder', None)
        if holder is not None:
            self._local.holder = None
            try:
                holder.conn.close()
            except Exception:
                pass


class PostgreSQLCursor:
    """Wrapper to provide SQLite-like cursor interface."""
    
    def __init__(self, cursor, connection):
        self._cursor = cursor
        self._connection = connection
        self.rowcount = cursor.rowcount
        self.lastrowid = None  # PostgreSQL doesn't have lastrowid like SQLite
    
    def execute(self, query, params=None):
        """Execute a query (for cursor.execute() calls)."""
        # This allows db.cursor().execute() pattern
        pg_query = query.replace('?', '%s')
        if params:
            self._cursor.execute(pg_query, params)
        else:
            self._cursor.execute(pg_query)
        self.rowcount = self._cursor.rowcount
        return self
    
    def executemany(self, query, params_list):
        """Execute many (for cursor.executemany() calls)."""
        pg_query = query.replace('?', '%s')
        self._cursor.executemany(pg_query, params_list)
        self.rowcount = self._cursor.rowcount
        return self
    
    def fetchone(self):
        """Fetch one row as tuple (SQLite compatibility)."""
        try:
            row = self._cursor.fetchone()
        except ValueError as e:
            # Handle timestamp conversion errors (e.g., year out of range)
            # This can happen if unix timestamps are stored as numbers
            if 'year' in str(e) and 'out of range' in str(e):
                log.warning(f"Timestamp conversion error (likely unix timestamp stored as number): {e}")
                # Try to fetch raw data without cursor conversion
                # Return None to avoid breaking the application
                return None
            raise
        
        if row is None:
            return None
        
        # Convert dict to tuple for SQLite compatibility
        if isinstance(row, dict):
            # Convert datetime objects back to unix timestamps
            import datetime
            converted_values = []
            for v in row.values():
                if isinstance(v, datetime.datetime):
                    # Convert to unix timestamp
                    converted_values.append(v.timestamp())
                else:
                    converted_values.append(v)
            return tuple(converted_values)
        return row
    
    def fetchall(self):
        """Fetch all rows as list of tuples."""
        rows = self._cursor.fetchall()
        # Convert dicts to tuples for SQLite compatibility
        if rows and isinstance(rows[0], dict):
            import datetime
            result = []
            for row in rows:
                converted_values = []
                for v in row.values():
                    if isinstance(v, datetime.datetime):
                        converted_values.append(v.timestamp())
                    else:
                        converted_values.append(v)
                result.append(tuple(converted_values))
            return result
        return rows
    
    def fetchmany(self, size=None):
        """Fetch many rows (SQLite compatibility)."""
        rows = self._cursor.fetchmany(size) if size else self._cursor.fetchmany()
        # Convert dicts to tuples
        if rows and isinstance(rows[0], dict):
            import datetime
            result = []
            for row in rows:
                converted_values = []
                for v in row.values():
                    if isinstance(v, datetime.datetime):
                        converted_values.append(v.timestamp())
                    else:
                        converted_values.append(v)
                result.append(tuple(converted_values))
            return result
        return rows
    
    def close(self):
        """Close the cursor."""
        self._cursor.close()
    
    def __iter__(self):
        """Make cursor iterable, yielding tuples."""
        import datetime
        for row in self._cursor:
            if isinstance(row, dict):
                converted_values = []
                for v in row.values():
                    if isinstance(v, datetime.datetime):
                        converted_values.append(v.timestamp())
                    else:
                        converted_values.append(v)
                yield tuple(converted_values)
            else:
                yield row
    
    def __enter__(self):
        """Context manager entry."""
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit."""
        if exc_type is None:
            self._connection.commit()
        else:
            self._connection.rollback()
        return False


# Global database instance
db = None
db_lock = threading.Lock()


def init_db():
    """Initialize the database connection."""
    global db
    if db is None:
        db = PostgreSQLAdapter()
    return db


def get_db():
    """Get the database instance."""
    global db
    if db is None:
        init_db()
    return db


# For backward compatibility with existing code that expects sqlite3 interface
def connect(*args, **kwargs):
    """Compatibility function that returns our adapter."""
    return get_db()

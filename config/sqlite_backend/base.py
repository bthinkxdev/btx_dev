"""SQLite that does not say "database is locked" to people.

Plain Django SQLite starts every transaction as a reader and only asks for the write lock at the first write. If another request
wrote in between, SQLite refuses at once ("database is locked") and ignores the timeout, because waiting could never help a
reader that is already out of date. Two changes remove that:

* Every transaction starts with ``BEGIN IMMEDIATE``, so it asks for the write lock up front and simply waits its turn.
* The file runs in WAL mode, so people reading a page are never blocked by someone saving, and the other way round.
"""
from django.db.backends.sqlite3 import base


class DatabaseWrapper(base.DatabaseWrapper):
    def get_new_connection(self, conn_params):
        conn = super().get_new_connection(conn_params)
        conn.execute('PRAGMA busy_timeout = 30000')
        conn.execute('PRAGMA journal_mode = WAL')       # stays in the file once set; harmless to repeat
        conn.execute('PRAGMA synchronous = NORMAL')     # safe with WAL: a crash can lose the last moments, never corrupt the file
        return conn

    def _start_transaction_under_autocommit(self):
        self.cursor().execute('BEGIN IMMEDIATE')

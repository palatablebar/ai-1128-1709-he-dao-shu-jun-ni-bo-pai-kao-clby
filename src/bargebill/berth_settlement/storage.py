SETTLEMENT_SCHEMA = '''
CREATE TABLE IF NOT EXISTS settlements (
    version INTEGER PRIMARY KEY,
    document TEXT UNIQUE NOT NULL,
    issued_at TEXT NOT NULL,
    operator TEXT NOT NULL,
    release_version INTEGER NOT NULL CHECK (release_version >= 1),
    kind TEXT NOT NULL CHECK (kind IN ('settlement', 'supplementary')),
    item_count INTEGER NOT NULL CHECK (item_count > 0),
    body TEXT NOT NULL
);
'''

HEAD = 'version, document, issued_at, operator, release_version, kind, item_count'


class SettlementRegister:
    """Append-only settlement statements sharing the signed register database."""

    def __init__(self, mooring_register):
        self.mooring_register = mooring_register
        with self.mooring_register.connection() as database:
            database.execute(SETTLEMENT_SCHEMA)

    def connection(self):
        return self.mooring_register.connection()

    def transaction(self):
        return self.mooring_register.transaction()


def version(database):
    return database.execute('SELECT COALESCE(MAX(version), 0) FROM settlements').fetchone()[0]

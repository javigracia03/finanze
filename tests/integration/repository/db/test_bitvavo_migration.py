import sqlite3

import pytest
import pytest_asyncio

from domain.data_init import DatasourceInitContext
from domain.native_entities import BITVAVO
from infrastructure.repository.db.client import DBClient
from infrastructure.repository.db.versions.v0.v13.v0130_3_bitvavo import (
    V01303Bitvavo,
)

_SCHEMA = """
    CREATE TABLE entities (
        id CHAR(36) PRIMARY KEY,
        name TEXT NOT NULL,
        natural_id TEXT,
        type VARCHAR(64) NOT NULL,
        origin VARCHAR(32) NOT NULL
    );
    CREATE TABLE sys_config (key TEXT PRIMARY KEY, value TEXT);
"""


@pytest_asyncio.fixture
async def setup():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    db_client = DBClient(conn)
    yield db_client, conn
    conn.close()


async def _upgrade(db_client):
    async with db_client.tx() as cursor:
        await V01303Bitvavo().upgrade(cursor, DatasourceInitContext(config=None))


@pytest.mark.asyncio
async def test_registers_bitvavo_as_native_crypto_exchange(setup):
    db_client, conn = setup

    await _upgrade(db_client)

    rows = conn.execute("SELECT * FROM entities").fetchall()
    assert [dict(row) for row in rows] == [
        {
            "id": str(BITVAVO.id),
            "name": "Bitvavo",
            "natural_id": None,
            "type": "CRYPTO_EXCHANGE",
            "origin": "NATIVE",
        }
    ]


@pytest.mark.asyncio
async def test_running_twice_keeps_a_single_row(setup):
    db_client, conn = setup

    await _upgrade(db_client)
    await _upgrade(db_client)

    count = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
    assert count == 1

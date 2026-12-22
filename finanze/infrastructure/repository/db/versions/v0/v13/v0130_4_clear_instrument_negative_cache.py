from domain.data_init import DatasourceInitContext
from infrastructure.repository.db.client import DBCursor
from infrastructure.repository.db.query_mixin import QueryMixin
from infrastructure.repository.db.upgrader import DBVersionMigration

# holdings listed in a currency other than their primary listing's were cached
# as having no prices before the broker's ticker was used to find them
SQL = """
      DELETE
      FROM instrument_no_result;

      DELETE
      FROM instrument_price_gap;
      """


class V01304ClearInstrumentNegativeCache(DBVersionMigration, QueryMixin):
    @property
    def name(self):
        return "v0.13.0:4_clear_instrument_negative_cache"

    async def upgrade(self, cursor: DBCursor, context: DatasourceInitContext):
        statements = self.parse_block(SQL)
        for statement in statements:
            await cursor.execute(statement)

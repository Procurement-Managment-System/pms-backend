"""MySQL compilers, plus primary keys returned from bulk_create().

PostgreSQL returns new primary keys from a multi-row INSERT; MySQL can't, so
Django leaves bulk-created objects without a pk. When Django asks for the new
keys, each row is inserted by its own statement and its key read from
LAST_INSERT_ID(), the same reliable mechanism Model.save() uses.
"""
from django.db.backends.mysql.compiler import (  # noqa: F401
    SQLAggregateCompiler,
    SQLCompiler,
    SQLDeleteCompiler,
    SQLUpdateCompiler,
)
from django.db.backends.mysql.compiler import SQLInsertCompiler as BaseSQLInsertCompiler
from django.db.models import AutoField


class SQLInsertCompiler(BaseSQLInsertCompiler):
    def execute_sql(self, returning_fields=None):
        if (
            not returning_fields
            or len(self.query.objs) <= 1
            or self.connection.mysql_is_mariadb
        ):
            return super().execute_sql(returning_fields)
        self.returning_fields = returning_fields
        opts = self.query.get_meta()
        # With returning fields, as_sql() yields one single-row INSERT per object.
        statements = self.as_sql()
        pk_field = returning_fields[0]
        collect_pks = isinstance(pk_field, AutoField) and len(statements) == len(self.query.objs)
        rows = []
        with self.connection.cursor() as cursor:
            for sql, params in statements:
                cursor.execute(sql, params)
                if collect_pks:
                    rows.append((self.connection.ops.last_insert_id(cursor, opts.db_table, pk_field.column),))
        if not collect_pks:
            return []
        converters = self.get_converters([pk_field.get_col(opts.db_table)])
        if converters:
            rows = self.apply_converters(rows, converters)
        return list(rows)

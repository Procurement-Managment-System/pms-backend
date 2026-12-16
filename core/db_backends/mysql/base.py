"""MySQL backend that also accepts MySQL 8.0.x servers.

Django 6.x requires MySQL 8.4+, but this project only needs features that
MySQL 8.0.13+ provides. Selected by DB_ENGINE=mysql in core/settings.py.
"""
from django.db.backends.mysql import base, features, operations, schema
from django.db.models import CharField, F, JSONField
from django.db.models.expressions import ExpressionList
from django.db.models.functions import Cast
from django.db.models.indexes import IndexExpression
from django.db.models.sql import Query

# JSON values are indexed as their normalized text (MySQL can't index JSON).
JSON_INDEX_LENGTH = 255


def _json_safe_expressions(model, fields, expressions, connection):
    """Return index expressions that cast JSON fields to text, or None if no JSON."""
    if expressions or not any(isinstance(field, JSONField) for field in fields):
        return None
    index_expressions = []
    for field in fields:
        expression = F(field.name)
        if isinstance(field, JSONField):
            expression = Cast(expression, CharField(max_length=JSON_INDEX_LENGTH))
        index_expression = IndexExpression(expression)
        index_expression.set_wrapper_classes(connection)
        index_expressions.append(index_expression)
    return ExpressionList(*index_expressions).resolve_expression(Query(model, alias_cols=False))


class DatabaseFeatures(features.DatabaseFeatures):
    minimum_database_version = (8, 0, 13)
    # Provided by core.db_backends.mysql.compiler (one INSERT per row).
    can_return_rows_from_bulk_insert = True


class DatabaseOperations(operations.DatabaseOperations):
    compiler_module = "core.db_backends.mysql.compiler"


class DatabaseSchemaEditor(schema.DatabaseSchemaEditor):
    def _alter_column_database_default_sql(self, model, old_field, new_field, drop=False):
        # MySQL 8.0 rejects "ALTER COLUMN ... SET DEFAULT (expr)" on TEXT/BLOB/JSON
        # columns but accepts the same default through MODIFY.
        if drop or self.connection.mysql_is_mariadb or not self._is_limited_data_type(new_field):
            return super()._alter_column_database_default_sql(model, old_field, new_field, drop)
        db_type = new_field.db_parameters(connection=self.connection)["type"]
        return (
            "MODIFY %s %s" % (self.quote_name(new_field.column), self._set_field_new_type(new_field, db_type)),
            [],
        )


    def _unique_sql(self, model, fields, name, *args, expressions=None, **kwargs):
        json_expressions = _json_safe_expressions(model, fields, expressions, self.connection)
        if json_expressions:
            fields, expressions = [], json_expressions
        return super()._unique_sql(model, fields, name, *args, expressions=expressions, **kwargs)

    def _create_unique_sql(self, model, fields, *args, expressions=None, **kwargs):
        json_expressions = _json_safe_expressions(model, fields, expressions, self.connection)
        if json_expressions:
            fields, expressions = [], json_expressions
        return super()._create_unique_sql(model, fields, *args, expressions=expressions, **kwargs)


class DatabaseWrapper(base.DatabaseWrapper):
    features_class = DatabaseFeatures
    ops_class = DatabaseOperations
    SchemaEditorClass = DatabaseSchemaEditor

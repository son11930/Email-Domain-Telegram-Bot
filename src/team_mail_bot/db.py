"""SQLAlchemy sessions; PostgreSQL in production, SQLite for isolated tests."""
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from .models import Base


def create_session_factory(database_url):
    options = {'pool_pre_ping': True}
    database_url = make_url(database_url)
    if database_url.drivername in ('postgres', 'postgresql'):
        database_url = database_url.set(drivername='postgresql+psycopg')
    is_sqlite = database_url.get_backend_name() == 'sqlite'
    if is_sqlite:
        options.update(connect_args={'check_same_thread': False}, poolclass=StaticPool)
    engine = create_engine(database_url, **options)
    if is_sqlite:
        @event.listens_for(engine, 'connect')
        def foreign_keys(connection, _):
            connection.execute('PRAGMA foreign_keys=ON')
    return sessionmaker(engine, expire_on_commit=False)

def _ensure_column(connection, dialect_name, table_name, existing_columns, column_name, column_ddl):
    if column_name in existing_columns:
        return False
    if dialect_name == 'postgresql':
        connection.execute(text(f'ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_ddl}'))
    else:
        connection.execute(text(f'ALTER TABLE {table_name} ADD COLUMN {column_name} {column_ddl}'))
    return True


def _apply_column_migrations(connection, dialect_name):
    inspector = inspect(connection)
    user_columns = {column['name'] for column in inspector.get_columns('users')}
    _ensure_column(connection, dialect_name, 'users', user_columns, 'platform', "VARCHAR(20) NOT NULL DEFAULT 'telegram'")

    order_columns = {column['name'] for column in inspector.get_columns('orders')}
    _ensure_column(connection, dialect_name, 'orders', order_columns, 'platform', "VARCHAR(20) NOT NULL DEFAULT 'telegram'")
    timestamp_type = 'TIMESTAMP WITH TIME ZONE' if dialect_name == 'postgresql' else 'DATETIME'
    if _ensure_column(connection, dialect_name, 'orders', order_columns, 'delivered_at', timestamp_type):
        connection.execute(text("UPDATE orders SET delivered_at = created_at "
                                "WHERE status = 'delivered' AND delivered_at IS NULL"))

    gw_columns = {column['name'] for column in inspector.get_columns('gateway_topups')}
    for col_name, col_ddl in (
        ('guest_quantity', 'INTEGER'),
        ('locked_price_units', 'BIGINT'),
        ('guest_token_hash', 'VARCHAR(64)'),
        ('fulfillment_status', 'VARCHAR(30)'),
    ):
        _ensure_column(connection, dialect_name, 'gateway_topups', gw_columns, col_name, col_ddl)


def _ensure_indexes(connection, engine):
    for table in Base.metadata.sorted_tables:
        for index in table.indexes:
            if engine.dialect.name in ('postgresql', 'sqlite'):
                quote = engine.dialect.identifier_preparer.quote
                columns = ', '.join(quote(expression.name) for expression in index.expressions)
                unique_sql = 'UNIQUE ' if index.unique else ''
                connection.execute(text(
                    f'CREATE {unique_sql}INDEX IF NOT EXISTS {quote(index.name)} '
                    f'ON {quote(table.name)} ({columns})'))
            else:
                index.create(connection, checkfirst=True)


def init_db(factory):
    engine = factory.kw['bind']
    with engine.begin() as connection:
        Base.metadata.create_all(connection)
        if engine.dialect.name == 'postgresql':
            roles = set(connection.scalars(text("SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated')")))
            for table in Base.metadata.sorted_tables:
                name = engine.dialect.identifier_preparer.quote(table.name)
                connection.execute(text(f'ALTER TABLE {name} ENABLE ROW LEVEL SECURITY'))
                connection.execute(text(f'REVOKE ALL ON TABLE {name} FROM PUBLIC'))
                for role in roles:
                    quoted_role = engine.dialect.identifier_preparer.quote(role)
                    connection.execute(text(f'REVOKE ALL ON TABLE {name} FROM {quoted_role}'))
        _apply_column_migrations(connection, engine.dialect.name)
        _ensure_indexes(connection, engine)

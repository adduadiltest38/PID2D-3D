"""SQLAlchemy engine + session factory. SQLite file lives at DATA_DIR/app.db."""
from collections.abc import Iterator

from fastapi import Request
from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy import literal as sa_literal
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import Settings


class Base(DeclarativeBase):
    pass


def _enable_sqlite_fks(dbapi_conn, _record) -> None:
    # SQLite ignores FOREIGN KEY constraints unless switched on per connection.
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA foreign_keys=ON")
    cur.close()


def init_db(settings: Settings) -> tuple[Engine, sessionmaker[Session]]:
    """Create data dir, engine and tables. Called once by the app factory."""
    from app.db import models  # noqa: F401  (registers tables on Base.metadata)

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        f"sqlite:///{settings.data_dir / 'app.db'}",
        connect_args={"check_same_thread": False},
    )
    event.listen(engine, "connect", _enable_sqlite_fks)
    Base.metadata.create_all(engine)
    add_missing_columns(engine)
    return engine, sessionmaker(engine, expire_on_commit=False)


def add_missing_columns(engine: Engine) -> None:
    """`create_all` never alters an existing table: add columns that newer models define.

    Only nullable columns or columns with a plain scalar default can be added this way.
    """
    existing = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not existing.has_table(table.name):
                continue
            have = {c["name"] for c in existing.get_columns(table.name)}
            for col in table.columns:
                if col.name in have:
                    continue
                ddl = f"ALTER TABLE {table.name} ADD COLUMN {col.name} {col.type.compile(engine.dialect)}"
                default = col.default.arg if col.default is not None and col.default.is_scalar else None
                if default is not None:
                    literal = sa_literal(default).compile(dialect=engine.dialect, compile_kwargs={"literal_binds": True})
                    ddl += f" NOT NULL DEFAULT {literal}"
                elif not col.nullable:
                    raise RuntimeError(f"cannot add NOT NULL column {table.name}.{col.name} without a default")
                conn.execute(text(ddl))
                if col.index:
                    conn.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{table.name}_{col.name} ON {table.name} ({col.name})"))


def get_db(request: Request) -> Iterator[Session]:
    """Dependency: one session per request."""
    with request.app.state.session_factory() as db:
        yield db

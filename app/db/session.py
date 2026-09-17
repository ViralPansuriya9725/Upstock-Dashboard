"""
SQLite via SQLAlchemy — one file, signal_system.db, separate from the
existing paper_trades.csv / open_positions.json used by web_dashboard.py.
"""
import os
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.models import Base

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "signal_system.db")
DATABASE_URL = os.environ.get("SIGNAL_DB_URL", f"sqlite:///{DB_PATH}")

# check_same_thread=False: the webhook view (request thread) and the
# worker (background thread) both open sessions against the same engine.
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {})
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_db():
    Base.metadata.create_all(engine)
    if DATABASE_URL.startswith("sqlite"):
        with engine.connect() as conn:
            from sqlalchemy import text
            for col, col_type in [
                ("instrument_key", "VARCHAR(64)"),
                ("quantity", "INTEGER DEFAULT 0"),
                ("lots", "INTEGER DEFAULT 1"),
                ("product", "VARCHAR(16) DEFAULT 'NRML'"),
            ]:
                try:
                    conn.execute(text(f"ALTER TABLE trades ADD COLUMN {col} {col_type}"))
                    conn.commit()
                except Exception:
                    pass


@contextmanager
def get_session():
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

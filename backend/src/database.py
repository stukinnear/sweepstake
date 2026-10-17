from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlmodel import SQLModel, create_engine as create_sync_engine
from sqlalchemy import create_engine, text
from sqlalchemy.engine.url import make_url
from src.config import settings
from src.logging_config import get_logger

logger = get_logger(__name__)

DATABASE_URL = settings.database_url
_IS_SQLITE = DATABASE_URL.startswith("sqlite")


def ensure_database_exists(database_url: str) -> None:
    """Connect to the server-level database (postgres) and create the
    target database if it doesn't exist. No-op for SQLite.
    """
    if _IS_SQLITE:
        return
    try:
        url = make_url(database_url)
        dbname = url.database
        if not dbname:
            return

        driver = "postgresql+psycopg2" if url.get_backend_name() == "postgresql" else url.get_backend_name()
        sync_url = url.set(drivername=driver, database="postgres")

        sync_engine = create_engine(sync_url, isolation_level="AUTOCOMMIT")
        with sync_engine.connect() as conn:
            exists = conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": dbname}
            ).scalar() is not None
            if not exists:
                conn.execute(text(f'CREATE DATABASE "{dbname}"'))
                logger.info("Created database %s", dbname)
    except Exception as e:
        logger.exception(f"Failed to ensure database exists for {database_url} - error: {e}")


# Ensure the target database exists before creating the async engine
ensure_database_exists(DATABASE_URL)

_debug = settings.debug

if _IS_SQLITE:
    engine = create_async_engine(DATABASE_URL, echo=_debug)
else:
    engine = create_async_engine(
        DATABASE_URL,
        echo=_debug,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_recycle=settings.db_pool_recycle,
        pool_pre_ping=True,
    )

AsyncSessionLocal = async_sessionmaker(
    engine,
    expire_on_commit=False,
)

async def get_db():
    async with AsyncSessionLocal() as session:
        yield session

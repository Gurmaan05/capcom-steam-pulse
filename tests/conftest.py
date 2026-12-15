import os

import pytest

from steampulse.config import load_dotenv
from steampulse.db import connect, migrate

load_dotenv()  # picks up TEST_DATABASE_URL from .env for local runs
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


@pytest.fixture
def conn():
    """A fresh, fully migrated database for each test.

    Database tests are skipped unless TEST_DATABASE_URL is set. As a safety net they
    refuse to run against a database whose name doesn't contain "test", because the
    fixture drops every table first.
    """
    if not TEST_DATABASE_URL:
        pytest.skip("Set TEST_DATABASE_URL to run the database tests")
    connection = connect(TEST_DATABASE_URL)
    dbname = connection.info.dbname
    if "test" not in dbname:
        connection.close()
        pytest.exit(f"Refusing to wipe database '{dbname}': its name must contain 'test'.", returncode=2)
    connection.execute("DROP SCHEMA IF EXISTS public CASCADE")
    connection.execute("CREATE SCHEMA public")
    migrate(connection)
    yield connection
    connection.close()

"""Use real Postgres so a skipped or simulated policy cannot give a green test."""

import os
import shutil
import subprocess
import time
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from hive.app.config import Settings
from hive.app.db import initialize


@pytest.fixture(scope="session")
def postgres_dsn():
    if dsn := os.getenv("HIVE_APP_TEST_DSN"):
        yield dsn
        return
    runtime = shutil.which("docker") or shutil.which("podman")
    if not runtime:
        pytest.fail("Install Docker or Podman, or set HIVE_APP_TEST_DSN to a test Postgres.")
    name = f"hiveapp-test-{uuid4().hex[:10]}"
    subprocess.run(
        [runtime, "run", "--rm", "-d", "--name", name, "-e", "POSTGRES_PASSWORD=fixture",
         "-p", "127.0.0.1::5432", "docker.io/library/postgres:18-alpine"],
        check=True, timeout=120,
    )
    try:
        address = subprocess.check_output([runtime, "port", name, "5432"], text=True).strip()
        dsn = f"postgresql://postgres:fixture@{address}/postgres"
        for _ in range(60):
            try:
                psycopg.connect(dsn, connect_timeout=2).close()
                break
            except psycopg.OperationalError:
                time.sleep(1)
        else:
            pytest.fail("The test Postgres did not start.")
        yield dsn
    finally:
        subprocess.run([runtime, "rm", "-f", name], check=True, timeout=30)


@pytest.fixture(scope="module")
def database(postgres_dsn):
    name = f"hiveapp_{uuid4().hex}"
    with psycopg.connect(postgres_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            admin.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD 'fixture'").format(
                sql.Identifier(name)))
            owner = make_conninfo(postgres_dsn, dbname=name)
            initialize(owner, name)
            yield owner, make_conninfo(owner, user=name, password="fixture")
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
            admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(name)))


@pytest.fixture
def settings(database):
    return Settings(_env_file=None, database_dsn=database[1],
                    public_origin="https://hive.example.invalid",
                    oidc_issuer="https://identity.example.invalid/fixture",
                    oidc_client_id="fictional-workspace", oidc_client_secret="fixture-secret",
                    oidc_group_claim="teams", admin_group="sample-admins",
                    session_secret="just-a-test-secret-for-the-example-workspace")

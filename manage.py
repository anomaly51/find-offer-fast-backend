"""Local runner; --demo always uses a separate PostgreSQL database."""
import argparse
import os
import subprocess
import sys
from pathlib import Path

import psycopg
import uvicorn
from psycopg import sql
from sqlalchemy.engine import make_url

from app.config import Settings


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    os.chdir(Path(__file__).resolve().parent)
    settings = Settings()
    if args.demo:
        if settings.app_env == "production":
            parser.error("Demo must not use production configuration")
        url = make_url(settings.database_url)
        name = url.database if url.database.endswith("_demo") else url.database + "_demo"
        admin_url = url.set(drivername="postgresql", database="postgres").render_as_string(hide_password=False)
        with psycopg.connect(admin_url, autocommit=True) as connection:
            if connection.execute("SELECT 1 FROM pg_database WHERE datname=%s", (name,)).fetchone() is None:
                connection.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(name), sql.Identifier(url.username)))
        os.environ["FOF_DATABASE_URL"] = url.set(database=name).render_as_string(hide_password=False)
        os.environ["FOF_DEMO_MODE"] = "true"
        os.environ["FOF_FCM_ENABLED"] = "false"
        os.environ["FOF_UPLOAD_DIR"] = "data/demo/photos"
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)
    uvicorn.run("app.main:app", host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()

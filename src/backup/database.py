from pathlib import Path
from sqlite3 import connect, Connection
import os

DB_NAME = "../../database.db"
SCHEMA_NAME = "../../schema.sql"

def get_connection():
    return connect(DB_NAME)

def create_database(schema_file):
    with get_connection() as conn:
        # Initialize database with provided schema, if it exists.
        with open(schema_file, "r") as f:
            conn.cursor().executescript(f.read())
        conn.commit()

def get_change_time(conn: Connection, file: Path, destination: str):
    filename = file.as_posix()
    result = conn.execute("SELECT change_time FROM files WHERE path=? AND destination=?", (filename, destination)).fetchone()
    if result:
        return result[0]

    return None

def get_all_change_times(conn: Connection):
    return conn.execute("SELECT path, destination, change_time FROM files")

def save_change_time(conn: Connection, filename: str, destination: str, change_time: float, update=False):
    if update:
        conn.execute("UPDATE files SET change_time=? WHERE path=? AND destination=?", (change_time, filename,  destination))
    else:
        conn.execute("INSERT INTO files (path, destination, change_time) VALUES (?, ?, ?)", (filename,  destination, change_time))

if not os.path.exists(DB_NAME):
    create_database(SCHEMA_NAME)

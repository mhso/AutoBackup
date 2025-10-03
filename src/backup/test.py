from sqlite3 import IntegrityError
from database import get_connection

with get_connection() as conn:
    conn.cursor().execute("CREATE TABLE temp123 (path NVARCHAR(256), destination NVARCHAR(256), change_time REAL NOT NULL, PRIMARY KEY (path, destination))")

    query_select = "SELECT path, change_time, destination FROM files"
    insert_query = "INSERT INTO temp123 (path, destination, change_time) VALUES (?, ?, ?)"
    for file, destination, change_time in conn.cursor().execute(query_select):
        try:
            conn.execute(insert_query, (file, destination, change_time))
        except IntegrityError:
            pass

    conn.cursor().execute("DROP TABLE files")

    conn.cursor().execute("ALTER TABLE temp123 RENAME TO files")
    
    conn.commit()

pragma journal = 'wal';
CREATE TABLE files (
    path NVARCHAR(256),
    destination NVARCHAR(256),
    change_time REAL NOT NULL,
    PRIMARY KEY (path, destination)
);
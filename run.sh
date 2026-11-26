tar -cjf /mnt/e/backup_linux/pacman_database.tar.bz2 /var/lib/pacman/local

pushd $(dirname $0)
cd src/backup
/home/mikkel/.local/bin/uv run run_backup.py
popd

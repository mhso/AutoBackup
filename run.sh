pushd $(dirname $0)
cd src/backup
/home/mikkel/.local/bin/pdm run run_backup.py
popd

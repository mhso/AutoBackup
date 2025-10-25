pushd $(dirname $0)
cd src/backup
/home/mikkel/.local/bin/pdm run main.py
popd

from argparse import ArgumentParser
from pathlib import Path

from src.backup.run_backup import create_dropbox_client, copy_file_remote, get_destinations

if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("file", type=str)
    parser.add_argument("destination", choices=("Local", "Dropbox"))
    args = parser.parse_args()

    file = Path(args.file)

    #file = Path("C:/Users/m_hoo/Videos/doom_un_tag1.mp4")
    destination = get_destinations(file, args.destination)[0]
    with create_dropbox_client() as dropbox:
        copy_file_remote(file, destination, file.stat().st_size, dropbox)

from argparse import ArgumentParser
from pathlib import Path

from dropbox import Dropbox

from main import get_dropbox_auth_token, copy_file_remote, get_destinations

if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("file", type=str)
    parser.add_argument("destination", choices=("Local", "Dropbox"))
    args = parser.parse_args()

    file = Path(args.file)

    #file = Path("C:/Users/m_hoo/Videos/doom_un_tag1.mp4")
    destination = get_destinations(file, args.destination)[0]
    with Dropbox(get_dropbox_auth_token(1000)) as dropbox:
        copy_file_remote(file, destination, file.stat().st_size, dropbox)

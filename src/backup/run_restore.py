from argparse import ArgumentParser

from common import create_dropbox_client, find_missing_files

if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("-d", "--destination", required=True, choices=("local", "dropbox"), default=None, help="Restore from either local or remote destination.")
    parser.add_argument("-f", "--files", type=str, nargs="+", help="Specify the files that should be restored.")
    args = parser.parse_args()

    with create_dropbox_client() as dropbox:
        missing_files = find_missing_files(unique_dirs, files_to_copy_sorted, dropbox, args)


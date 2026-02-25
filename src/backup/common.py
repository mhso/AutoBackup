import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from time import time
from typing import Any, Dict, List, Set
from argparse import Namespace
from pathlib import Path
from sys import platform

from dropbox import Dropbox
from dropbox.files import ListFolderResult
import requests

@dataclass
class Destination:
    name: str
    root_folder: str
    remote: bool
    description: str = field(default_factory=str, init=False)
    full_path: Path | None = None

    def format_path(self):
        return self.full_path.as_posix() if self.remote else str(self.full_path)

    def copy(self):
        return Destination(self.name, self.root_folder, self.remote, self.full_path)

    def __post_init__(self):
        self.description = f"{self.name} ({self.root_folder})"

BACKUP_DESTINATIONS = {
    "/mnt/c": [Destination("local", "/mnt/d", False), Destination("dropbox", "/backup_C", True)],
    "/mnt/d": [Destination("local", "/mnt/e", False), Destination("dropbox", "/backup_D", True)],
    "/mnt/e": [Destination("local", "/mnt/c", False), Destination("dropbox", "/backup_E", True)],
    "/mnt/g": [Destination("local", "/mnt/f", False), Destination("dropbox", "/backup_G", True)],
    "/": [Destination("local", "/mnt/e", False), Destination("dropbox", "/backup_linux", True)],
}
DROPBOX_INVALID_CHARS = ["/", "\\", ">", "<", ":", "|", "?", "*", "~"]

def get_drive(path: Path):
    if platform == "linux":
        if len(path.parts) > 2 and path.parts[1] == "mnt":
            return f"/{path.parts[1]}/{path.parts[2]}"

        return path.parts[0]

    return path.drive

def get_drive_name(path: Path):
    if platform == "linux":
        if len(path.parts) > 2 and path.parts[1] == "mnt":
            return path.parts[2]

        return "linux"

    return path.drive[0]

def _dropbox_safe_filename(path: str):
    dirname = os.path.dirname(path)
    filename = os.path.basename(path)

    if filename == "desktop.ini":
        filename = "desktop_ini.ini"
    elif filename == "Thumbs.db":
        filename = "Thumbs_db.db"

    for c in DROPBOX_INVALID_CHARS:
        if c in filename:
            filename = filename.replace(c, "")

    split = filename.split(".")
    if len(split) == 1:
        return f"{dirname}/{filename}"

    if len(split) > 2:
        return dirname + "/" + "_".join(split[:-1]) + split[-1]

    if split[0] == "" or split[1] == "":
        if split[0] == "":
            return f"{dirname}/{split[1]}"
        else:
            return f"{dirname}/{split[0]}"

    return f"{dirname}/{filename}"

def get_destinations(path: Path, filter_name: str | None = None) -> List[Destination]:
    """
    Get the backup paths where the given path should be copied to.
    """
    drive = get_drive(path)
    destination_list = [destination.copy() for destination in BACKUP_DESTINATIONS[drive]]
    letter = get_drive_name(path)
    root = drive if drive.endswith("/") else f"{drive}/"
    path_without_root = path.as_posix().removeprefix(root)

    destinations = []
    for destination in destination_list:
        if filter_name and destination.name != filter_name:
            continue

        if destination.remote:
            file_path = _dropbox_safe_filename(path_without_root)
        else:
            file_path = f"backup_{letter}/{path_without_root}"

        destination.full_path = Path(f"{destination.root_folder}/{file_path}")
        destinations.append(destination)

    return destinations

def find_missing_files(directories: Set[Path], all_files: List[Path], dropbox: Dropbox, args: Namespace):
    found_files = {}

    # For remote destinations, get all folders recursively in one call
    for drive in BACKUP_DESTINATIONS:
        found_files[drive] = {}

        # Check if we need to search in the given drive or not
        if not any(get_drive(f) == drive for f in all_files):
            continue

        for destination in BACKUP_DESTINATIONS[drive]:
            if args.destination is not None and destination.name != args.destination:
                continue

            found_files[drive][destination.name] = set()

            if destination.remote:
                result: ListFolderResult = dropbox.files_list_folder(destination.root_folder, recursive=True)
                for entry in result.entries:
                    path = Path(entry.path_lower)
                    found_files[drive][destination.name].add(path.as_posix())

                while result.has_more:
                    result: ListFolderResult = dropbox.files_list_folder_continue(result.cursor)
                    for entry in result.entries:
                        path = Path(entry.path_lower)
                        found_files[drive][destination.name].add(path.as_posix())

    # For local destinations, go through all directories and find files in each
    if args.destination is None or args.destination == "local":
        for root in directories:
            destinations = get_destinations(root, "local")

            for destination in destinations:
                for file in root.glob("*"):
                    location = get_destinations(file, "local")[0]
                    if location.full_path.exists():
                        found_files[get_drive(root)][destination.name].add(location.full_path.as_posix().lower())

    all_missing_files = {}
    for file in all_files:
        all_missing_files[file] = {}
        file_destinations = get_destinations(file, args.destination)
        for destination in file_destinations:
            if destination.full_path.as_posix().lower() in found_files[get_drive(file)][destination.name]:
                all_missing_files[file][destination.name] = False
            else:
                all_missing_files[file][destination.name] = True

    return all_missing_files

def _get_dropbox_secrets() -> Dict[str, Any]:
    with open("../../secrets.json", "r", encoding="utf-8") as fp:
        secret_data = json.load(fp)

    # Get a fresh access token, if the current token expires soon
    if secret_data["access_token"]["expires"] < time():
        url = "https://api.dropbox.com/oauth2/token"
        data = {
            "refresh_token": secret_data["refresh_token"],
            "grant_type": "refresh_token",
            "client_id": secret_data["app_key"],
            "client_secret": secret_data["app_secret"],
        }
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
    
        response = requests.post(url, data=data, headers=headers)
        json_data = response.json()

        secret_data["access_token"]["token"] = json_data["access_token"]
        secret_data["access_token"]["expires"] = time() + json_data["expires_in"]

        with open("../../secrets.json", "w", encoding="utf-8") as fp:
            json.dump(secret_data, fp, indent=4)

    return secret_data

def create_dropbox_client(timeout: int = 100) -> Dropbox:
    secrets_data = _get_dropbox_secrets()

    token = secrets_data["access_token"]["token"]
    token_expires = datetime.fromtimestamp(secrets_data["access_token"]["expires"])
    refresh_token = secrets_data["refresh_token"]
    app_key = secrets_data["app_key"]
    app_secret = secrets_data["app_secret"]

    return Dropbox(
        token,
        timeout=timeout,
        oauth2_access_token_expiration=token_expires,
        oauth2_refresh_token=refresh_token,
        app_key=app_key,
        app_secret=app_secret,
    )

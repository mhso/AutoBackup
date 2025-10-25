import asyncio
import json
import multiprocessing.connection
import os
import shutil
import math
import multiprocessing
import asyncssh
from dataclasses import dataclass, field
from subprocess import Popen, PIPE
from sys import platform
from loguru import logger
from argparse import ArgumentParser, Namespace
from sqlite3 import IntegrityError, OperationalError
from time import sleep, time
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple
from datetime import datetime

from dropbox import Dropbox
from dropbox.exceptions import ApiError
from dropbox.files import (
    WriteMode,
    UploadError,
    CreateFolderError,
    UploadSessionStartResult,
    UploadSessionCursor,
    CreateFolderBatchLaunch,
    CreateFolderBatchJobStatus,
    GetMetadataError,
    ListFolderResult,
    CommitInfo,
)
import requests

from database import get_connection, get_all_change_times, save_change_time

@dataclass
class Rule:
    score: int
    only_files: bool = False
    only_folders: bool = False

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
}
STATIC_FILE_TYPES = set(
    ["png", "jpg", "bmp", "gif", "webp", "mkv", "webm", "mp4", "mov", "mpg", "mpeg", "dem"]
)
IGNORED_FILE_TYPES = set(
    ["exe", "vfo", "bak", "dll", "jar", "dat", "msi", "sfk", "asx", "modd", "moff", "iso"]
)

FILE_UNCHANGED = 0
FILE_MISSING_AT_DESTINATION = 1
FILE_MISSING_IN_DATABASE = 2
FILE_CHANGED = 3

MATCH_ALL = 0
ONLY_FILES = 1
ONLY_FOLDERS = 2

ALLOW_RULES: Dict[Path, Rule] = {}
DENY_RULES: Dict[Path, Rule] = {}

DROPBOX_MAX_BYTES = 1024 * 1024 * 150
DROPBOX_CHUNK_SIZE = 1024 * 1024 * 25
DROPBOX_INVALID_CHARS = ["/", "\\", ">", "<", ":", "|", "?", "*", "~"]

def explode_path(path: Path):
    path_parts = [path]
    while str(path) != path.anchor:
        path = path.parent
        path_parts.append(path)

    return list(path_parts)

def get_path_score(path: Path):
    return 0 if path.is_file() else -len(path.parts)

def expand_rules(ruleset: Set[Tuple[Path, int]], other_ruleset: Set[Tuple[Path, int]], value_dict: Dict[Path, Rule], look_up: bool):
    ruleset_1 = ruleset if look_up else other_ruleset
    ruleset_2 = other_ruleset if look_up else ruleset

    for path, match_code in ruleset_1:
        exploded = explode_path(path)

        only_files = match_code == ONLY_FILES
        only_folders = match_code == ONLY_FOLDERS

        include_up_to = 0
        for index, part in enumerate(exploded):
            if (part, match_code) in ruleset_2:
                include_up_to = index

        if include_up_to == 0 and not look_up:
            continue

        for index, part in enumerate(exploded):
            if index <= include_up_to:
                score = get_path_score(part) - index
                if (part, match_code) in other_ruleset:
                    score -= 1

                default = Rule(-math.inf, only_files, only_folders)
                value_dict[part] = Rule(max(value_dict.get(part, default).score, score), only_files, only_folders)

def parse_rules(lines: List[str]):
    allow_rules = set()
    deny_rules = set()
    for line in lines:
        stripped = line.strip()

        if stripped == "" or stripped.startswith("#"):
            continue

        deny = stripped.startswith("!")
        if deny:
            stripped = stripped.removeprefix("!")

        match_code = MATCH_ALL
        only_match_files = stripped.startswith("|")
        only_match_folders = stripped.startswith(":")
        if only_match_files:
            stripped = stripped.removeprefix("|")
            match_code = ONLY_FILES
        elif only_match_folders:
            stripped = stripped.removeprefix(":")
            match_code = ONLY_FOLDERS

        path = Path(stripped).resolve()
        if deny and path not in allow_rules:
            deny_rules.add((path, match_code))

        elif not deny and path not in deny_rules:
            allow_rules.add((path, match_code))

    expand_rules(allow_rules, deny_rules, ALLOW_RULES, True)
    expand_rules(allow_rules, deny_rules, ALLOW_RULES, False)
    expand_rules(deny_rules, allow_rules, DENY_RULES, True)
    expand_rules(deny_rules, allow_rules, DENY_RULES, False)

def get_rule_parameters(path: Path, rule_dict: Dict[Path, Rule]):
    if rule := rule_dict.get(path):
        match_files = rule.only_files
        match_folders = rule.only_folders
        score = rule.score
    else:
        match_files = False
        match_folders = False
        score = -math.inf

    return score, match_files, match_folders

def get_elements_to_copy(path: Path) -> List[Path]:
    best_allow_score, only_allow_files, only_allow_folders = get_rule_parameters(path, ALLOW_RULES)
    best_deny_score, only_deny_files, only_deny_folders = get_rule_parameters(path, DENY_RULES)

    # If no deny rules exist lower in the directory tree, copy the whole directory
    # or file immediately
    if math.isinf(best_deny_score) and not only_allow_files and not only_allow_folders:
        return [path]

    # If an allow rule takes precedence over a deny rule further down the tree,
    # recurse down the directory 
    if best_allow_score >= best_deny_score:
        all_subfiles = []
        for child in path.glob("*"):
            if only_allow_files and child.is_file():
                all_subfiles.append(child)
            elif only_allow_folders and child.is_dir():
                all_subfiles.append(child)
            elif not only_allow_files and not only_allow_folders:
                all_subfiles.extend(get_elements_to_copy(child))

        return all_subfiles

    return []

def get_file_ext(file: Path):
    return file.suffix.removeprefix(".").lower()

def get_file_change_status(new_change_time: float, old_change_time: float | None, file_missing: bool):
    if file_missing:
        return FILE_MISSING_AT_DESTINATION
    elif old_change_time is None:
        return FILE_MISSING_IN_DATABASE
    elif old_change_time + 1 < new_change_time:
        return FILE_CHANGED

    return FILE_UNCHANGED

def file_exists_at_destination(destination: Destination, dropbox: Dropbox):
    if destination.remote:
        try:
            dropbox.files_get_metadata(destination.format_path())
            return True
        except ApiError as exc:
            if not isinstance(exc.error, GetMetadataError):
                raise exc

            return False
    else:
        return destination.full_path.exists()

def has_element_changed(source: Path, change_time: float, old_change_time: float | None, file_missing: bool):
    # Look at change_time in database
    status = get_file_change_status(change_time, old_change_time, file_missing)

    # If file is static type (images/videos), we only copy it once and never care
    # whether it has changed
    if status in (FILE_CHANGED, FILE_MISSING_IN_DATABASE) and get_file_ext(source) in STATIC_FILE_TYPES:
        return False, status

    return bool(status), status

def get_files_to_copy(element: Path) -> List[Path]:
    try:
        if element.is_file():
            if get_file_ext(element) not in IGNORED_FILE_TYPES:
                return [element]

            return []
    except OSError:
        return []

    if element.name in (".venv", "venv", ".git", "__pycache__", ".pytest_cache"):
        return []

    children = list(element.glob("*"))
    try:
        if any(child.is_dir() and child.name == ".git" for child in children):
            return []
    except OSError:
        return []

    files = []
    for child in children:
        files.extend(get_files_to_copy(child))

    return files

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

def get_drive(path: Path):
    if platform == "linux":
        return f"/{path.parts[1]}/{path.parts[2]}"

    return path.drive

def get_drive_name(path: Path):
    if platform == "linux":
        return path.parts[2]

    return path.drive[0]

def get_destinations(path: Path, filter_name: str | None = None) -> List[Destination]:
    """
    Get the backup paths where the given path should be copied to.
    """
    drive = get_drive(path)
    destination_list = [destination.copy() for destination in BACKUP_DESTINATIONS[drive]]
    letter = get_drive_name(path)
    path_without_root = path.as_posix().removeprefix(f"{drive}/")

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

def create_missing_directories(root_directories: Set[Path], all_directories: Set[Path], dropbox: Dropbox, args: Namespace):
    local_directories = []
    remote_directories = []
    if args.destination is None or args.destination == "local":
        for folder in root_directories:
            destinations = get_destinations(folder, "local")
            for destination in destinations:
                local_directories.append(destination)

    if args.destination is None or args.destination == "dropbox":
        for folder in all_directories:
            destinations = get_destinations(folder, "dropbox")
            for destination in destinations:
                remote_directories.append(destination.format_path())

    # Create missing local directories
    for destination in local_directories:
        if not destination.full_path.exists():
            os.makedirs(str(destination.format_path()))

    # Create missing remote directories 
    if remote_directories:
        try:
            task: CreateFolderBatchLaunch = dropbox.files_create_folder_batch(remote_directories, force_async=True)
            job_id = task.get_async_job_id()
            while True:
                status: CreateFolderBatchJobStatus = dropbox.files_create_folder_batch_check(job_id)
                if not status.is_in_progress():
                    break

                sleep(1)

        except ApiError as exc:
            if not isinstance(exc.error, CreateFolderError):
                raise exc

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
    if args.destination is None or destination.name == "local":
        for root in directories:
            destinations = get_destinations(root, "local")

            for destination in destinations:
                for file in root.glob("*"):
                    location = get_destinations(file, "local")[0]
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

def _copy_file_in_chunks(file: Path, destination: Destination, file_size: int, dropbox: Dropbox):
    logger.debug(f"Starting upload of {file}")
    with file.open("rb") as fp:
        session: UploadSessionStartResult = dropbox.files_upload_session_start(fp.read(DROPBOX_CHUNK_SIZE))
        offset = fp.tell()
        while True:
            bytes_to_add = fp.read(DROPBOX_CHUNK_SIZE)

            cursor = UploadSessionCursor(session.session_id, offset)

            if offset + len(bytes_to_add) < file_size:
                #logger.debug(f"Adding {len(bytes_to_add)} bytes to {file} ({offset} / {file_size} - {int((offset / file_size) * 100)}%)")
                dropbox.files_upload_session_append_v2(bytes_to_add, cursor)
            else:
                logger.debug(f"Done with {file}")
                commit = CommitInfo(destination.format_path(), WriteMode.overwrite)
                dropbox.files_upload_session_finish(bytes_to_add, cursor, commit)
                break

            offset = fp.tell()

def copy_file_remote(file: Path, destination: Destination, file_size: int, dropbox: Dropbox):
    if file_size > DROPBOX_MAX_BYTES:
        _copy_file_in_chunks(file, destination, file_size, dropbox)
    else:
        try:
           dropbox.files_upload(file.read_bytes(), destination.format_path(), WriteMode.overwrite)
        except ApiError as exc:
            if not isinstance(exc.error, UploadError):
                raise exc

            print("Upload error for:", file.as_posix(), exc.error)

def copy_file_locally(file: Path, destination: Destination):
    shutil.copy(str(file), destination.format_path())

def process_file(file: Path, change_times: Dict[str, float], files_missing: Dict[str, bool], dropbox: Dropbox, args: Namespace):
    destinations = get_destinations(file, args.destination)
    file_stat = file.stat()
    file_size = file_stat.st_size
    new_change_time = file_stat.st_mtime

    if args.no_copy:
        # Get the file's latest change time from the database and check
        # if the file has changed since then or isn't in the database
        change_status = FILE_UNCHANGED
        for _ in range(5):
            try:
                change_status = get_file_change_status(new_change_time, change_times.get("local"), files_missing.get("local", False))
                break
            except OperationalError as exc:
                print(exc)
                sleep(0.5)

        return new_change_time, file_size, [change_status], []

    # Go through each destination drive and copy the file to it, if the file
    # has changed since last backup or if the file isn't at the destination
    change_statuses = []
    for destination in destinations:
        success = False
        for _ in range(5):
            try:
                do_copy, change_status = has_element_changed(file, new_change_time, change_times.get(destination.name), files_missing.get(destination.name, False))

                if args.force_copy or do_copy:
                    if destination.remote:
                        copy_file_remote(file, destination, file_size, dropbox)
                    else:
                        if args.force_copy or change_status == FILE_CHANGED:
                            os.remove(str(destination.format_path()))

                        copy_file_locally(file, destination)

                change_statuses.append(change_status)

                success = True
                break
            except ApiError as exc:
                print(f"APIError for {file.as_posix()}: {exc}")
                break
            except (OSError, OperationalError) as exc:
                print(exc)
                sleep(0.5)

        if not success:
            change_statuses.append(None)

    return new_change_time, file_size, change_statuses, destinations

def get_dropbox_secrets() -> Dict[str, Any]:
    with open("../../secrets.json", "r", encoding="utf-8") as fp:
        secret_data = json.load(fp)

    # Get a fresh access token, if the current token expires soon
    if secret_data["access_token"]["expires"] < time():
        print("Dropbox Authorization Token expired, fetching new one...")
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

def create_dropbox_client(timeout: int = 100):
    secrets_data = get_dropbox_secrets()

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

def worker_func(pipe: multiprocessing.connection.Connection, args: Namespace):
    with create_dropbox_client(5000) as dropbox:
        while True:
            data = pipe.recv()
            if data is None:
                break

            file, change_times, files_missing = data

            change_time, file_size, change_statuses, destinations = process_file(file, change_times, files_missing, dropbox, args)
            pipe.send((file, change_time, file_size, change_statuses, destinations))

def format_size(size_bytes: int):
    size_fmt = size_bytes / 1024
    unit = "KB"
    if size_fmt > 1024:
        size_fmt /= 1024
        unit = "MB"
        if size_fmt > 1024:
            size_fmt /= 1024
            unit = "GB"

    return f"{size_fmt:.2f} {unit}"

def print_progress(processed, num_new, num_changed, num_miss, total_files, sizes_bytes, files_with_errors, num_skips):
    pct = (processed / total_files) * 100
    size_fmt = format_size(sizes_bytes)

    destination_desc = []
    for destination_name in num_new:
        new = num_new.get(destination_name, 0)
        changed = num_changed.get(destination_name, 0)
        miss = num_miss.get(destination_name, 0)
        skipped = num_skips.get(destination_name, 0)
        errors = len(files_with_errors.get(destination_name, []))

        copied = new + changed + miss

        desc = (
            f"[{destination_name.capitalize()}: {errors} err, copy {copied} ({new} new, "
            f"{changed} chng, {miss} miss), {skipped} skip]"
        )
        destination_desc.append(desc)

    print(
        f"Done {processed}/{total_files} ({pct:.2f}%) {size_fmt}. "
        f"{' - '.join(destination_desc)}...", end="\r"
    )

async def send_logfile():
    with open("../../secrets.json", "r", encoding="utf-8") as fp:
        data = json.load(fp)

    password = data["ssh_pass"]

    await asyncssh.scp("../../log.log", "192.168.0.225:/home/mikkel/backup.log", username="mikkel", passphrase=password)

def is_backup_running():
    command = r"pgrep python -a | grep -P '.+backup\/\.venv\/bin\/python main\.py' | awk '{ print $1 }'"

    with Popen(command, stdout=PIPE, shell=True, text=True, universal_newlines=True) as p:
        output = p.communicate()[0]
        if output is None:
            return False

        output = output.strip()
        if output == "":
            return False

        try:
            return os.getpid() != int(output)
        except ValueError:
            return False

    return False

if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("-nc", "--no-copy", action="store_true", help="Don't copy, only calculate and save file stats.")
    parser.add_argument("-fc", "--force-copy", action="store_true", help="Force copy, even if file has not changed.")
    parser.add_argument("-vf", "--validate-files", action="store_true", help="List files that have not been copied yet.")
    parser.add_argument("-vd", "--validate-database", action="store_true", help="List files that are not present in the database.")
    parser.add_argument("-l", "--list-files", action="store_true", help="List files that would be copied, but don't copy.")
    parser.add_argument("-v", "--verbose", action="store_true", help="Print debug output.")
    parser.add_argument("-d", "--destination", choices=("local", "dropbox"), default=None, help="Limit backup of files to either local or to remote destination.")
    args = parser.parse_args()

    def print_debug(*values, sep: str = " ", end: str = "\n", file = None):
        if args.verbose:
            print(*values, sep=sep, end=end, file=file)

    # Check if another process doing backup is already running
    argument_set = False
    for arg in args.__dict__:
        val = getattr(args, arg)
        if arg != "verbose" and isinstance(val, bool) and val:
            argument_set = True
            break

    if not argument_set and is_backup_running():
        print("Backup is already running, exiting...")
        exit(0)

    # Setup some simple logging
    logger.add("../../log.log", serialize=True, rotation="10MB")

    time_start = time()

    # Read the file with rules for what to copy
    with open("../../paths.txt", "r", encoding="utf-8") as fp:
        parse_rules(reversed(fp.readlines()))

    print_debug("Finding files to copy...")
    elements_to_copy = set()
    for path in ALLOW_RULES:
        elements_to_copy.update(get_elements_to_copy(path))

    files_to_copy = set()
    for element in elements_to_copy:
        print_debug(f"Looking at {element}...", end="\r")
        files_in_folder = get_files_to_copy(element)
        flavor_text = f"Found {len(files_in_folder)} files" if files_in_folder else "Skipping..."
        print_debug(f"Looking at {element}... {flavor_text}")
        files_to_copy.update(files_in_folder)

    unique_dirs = set()
    for file in files_to_copy:
        unique_dirs.add(file.parent if file.is_file() else file)

    unique_dirs_sorted = sorted(list(unique_dirs), key=lambda p: len(p.parts), reverse=True)
    directory_roots = set()
    directory_parts = set()
    for directory in unique_dirs_sorted:
        if directory not in directory_parts:
            for index in range(1, len(directory.parts)):
                directory_parts.add(Path("/".join(directory.parts[:index])))

            directory_roots.add(directory)

    # Sort files by name
    files_to_copy_sorted = sorted(files_to_copy, key=lambda f: f.as_posix(), reverse=True)

    if args.list_files:
        for path in unique_dirs_sorted:
            print(path)

        print("=" * 20, "Allow rules", "=" * 20)
        for path in ALLOW_RULES:
            print(f"{path}: {ALLOW_RULES[path]}")

        print("=" * 20, "Deny rules", "=" * 20)
        for path in DENY_RULES:
            print(f"{path}: {DENY_RULES[path]}")

        exit(0)

    # Copy all the files
    num_files = len(files_to_copy_sorted)
    if num_files == 0:
        logger.info("No files to copy, exiting...")
        exit(0)

    print(f"Found {num_files} total files")

    if args.validate_files:
        with create_dropbox_client() as dropbox:
            missing_files = find_missing_files(unique_dirs, files_to_copy_sorted, dropbox, args)

        present_by_destination = {}
        for file in missing_files:
            for destination in missing_files[file]:
                if destination not in present_by_destination:
                    present_by_destination[destination] = []

                if missing_files[file][destination]:
                    present_by_destination[destination].append(file)

        for destination in present_by_destination:
            print(f"===== Destination: '{destination}' =====")
            print(len(present_by_destination[destination]), "missing files")
            if len(present_by_destination[destination]) < 50:
                for file in present_by_destination[destination]:
                    print("-", file.as_posix())

        exit(0)

    print_debug("Fetching old change times for all files from database...")
    with get_connection() as db_conn:
        all_change_times = get_all_change_times(db_conn)
        file_change_times = {}
        for file, destination, change_time in all_change_times:
            path = Path(file)
            if path in files_to_copy:
                if path not in file_change_times:
                    file_change_times[path] = {}

                file_change_times[path][destination] = change_time

        if args.validate_database:
            present_by_destination = {}
            for file in file_change_times:
                for destination in file_change_times[file]:
                    if destination not in present_by_destination:
                        present_by_destination[destination] = set()
    
                    present_by_destination[destination].add(file)

            for destination in present_by_destination:
                missing = files_to_copy.difference(present_by_destination[destination])
                print(f"===== Destination: '{destination}' =====")
                print(len(missing), "missing files")
                if len(missing) < 50:
                    for file in missing:
                        print("-", file.as_posix())

            exit(0)

        # Create any missing directories at the destinations
        with create_dropbox_client() as dropbox:
            print_debug("Creating missing folders...")
            create_missing_directories(directory_roots, unique_dirs, dropbox, args)
            print_debug("Finding missing files...")
            missing_files = find_missing_files(unique_dirs, files_to_copy_sorted, dropbox, args)

        files_with_errors = {}
        processed = 0
        total_size = 0
        skipped_files = {}
        changed_files = {}
        missing_db_files = {}
        new_files = {}

        num_processes = min(num_files, 16)
        pipes = []
        processes = []
        for _ in range(num_processes):
            conn_1, conn_2 = multiprocessing.Pipe()
            process = multiprocessing.Process(target=worker_func, args=(conn_2, args))
            process.start()

            file = files_to_copy_sorted.pop()

            conn_1.send((file, file_change_times.get(file, {}), missing_files.get(file, {})))
            pipes.append(conn_1)
            processes.append(process)

        try:
            while processed < num_files:
                for pipe in multiprocessing.connection.wait(pipes):
                    file, change_time, file_size, statuses, destinations = pipe.recv()
                    filename = file.as_posix()

                    processed += 1
                    total_size += file_size

                    for status, destination in zip(statuses, destinations):
                        if destination.name not in files_with_errors:
                            files_with_errors[destination.name] = []

                        if status is None:
                            files_with_errors[destination.name].append(filename)
                            continue

                        if destination.name not in changed_files:
                            changed_files[destination.name] = 0

                        if destination.name not in new_files:
                            new_files[destination.name] = 0

                        if destination.name not in missing_db_files:
                            missing_db_files[destination.name] = 0

                        if destination.name not in skipped_files:
                            skipped_files[destination.name] = 0

                        if status:
                            if status == FILE_CHANGED:
                                changed_files[destination.name] += 1
                            elif status == FILE_MISSING_AT_DESTINATION:
                                new_files[destination.name] += 1
                            elif status == FILE_MISSING_IN_DATABASE:
                                if get_file_ext(file) in STATIC_FILE_TYPES:
                                    skipped_files[destination.name] += 1
                                else:
                                    missing_db_files[destination.name] += 1

                            try:
                                update = destination.name in file_change_times.get(file, {})
                                save_change_time(db_conn, filename, destination.name, change_time, update)
                            except IntegrityError as exc:
                                pass
                        else: # If file is unchanged, skip it
                            skipped_files[destination.name] += 1

                    # Send new file to process
                    if files_to_copy_sorted:
                        file = files_to_copy_sorted.pop()
                        pipe.send((file, file_change_times.get(file, {}), missing_files.get(file, {})))

                    if args.verbose:
                        print_progress(processed, new_files, changed_files, missing_db_files, num_files, total_size, files_with_errors, skipped_files)

        except Exception:
            logger.exception("Exception during copying!")

        finally:
            db_conn.commit()
            for pipe in pipes:
                pipe.send(None)

    if args.verbose:
        print_progress(processed, new_files, changed_files, missing_db_files, num_files, total_size, files_with_errors, skipped_files)

    while any(p.is_alive() for p in processes):
        sleep(0.1)

    size_fmt = format_size(total_size)
    all_changed_files = sum(files for files in changed_files.values())
    all_new_files = sum(files for files in new_files.values())

    logger.bind(
        processed_files=processed,
        total_size=total_size,
        new_files=new_files,
        changed_files=changed_files,
        skipped_files=skipped_files,
        missing_files=missing_db_files,
        files_with_errors=files_with_errors,
    ).info(
        f"Successfully processed {num_files} files, copied "
        f"{all_changed_files + all_new_files} ({size_fmt}) in "
        f"{time() - time_start:.2f} seconds."
    )

    for destination in files_with_errors:
        if files_with_errors[destination]:
            print(f"The following {len(files_with_errors[destination])} files could not be copied for destination '{destination.capitalize()}':")
            for file in files_with_errors[destination]:
                print("-", file)

    # Send log file to server so we can track backup status
    asyncio.run(send_logfile())

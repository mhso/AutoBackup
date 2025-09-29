from dataclasses import dataclass, field
import json
import multiprocessing.connection
import os
import shutil
import math
import multiprocessing
from loguru import logger
from argparse import ArgumentParser, Namespace
from sqlite3 import Connection, IntegrityError, OperationalError
from time import sleep, time
from pathlib import Path
from typing import Dict, List, Set, Tuple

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
    CommitInfo
)

from database import get_connection, get_change_time, save_change_time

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

    def __post_init__(self):
        self.description = f"{self.name} ({self.root_folder})"

BACKUP_DESTINATIONS = {
    "C:": [Destination("Local", "D:", False), Destination("Dropbox", "/backup_C", True)],
    "D:": [Destination("Local", "E:", False), Destination("Dropbox", "/backup_D", True)],
    "E:": [Destination("Local", "C:", False), Destination("Dropbox", "/backup_E", True)],
    "G:": [Destination("Local", "F:", False), Destination("Dropbox", "/backup_G", True)],
}
STATIC_FILE_TYPES = set(
    ["png", "jpg", "bmp", "gif", "webp", "mkv", "webm", "mp4", "mov", "mpg", "mpeg"]
)
IGNORED_FILE_TYPES = set(
    ["exe", "vfo", "bak", "dll", "jar", "dat", "msi", "sfk", "asx"]
)

FILE_UNCHANGED = 0
FILE_MISSING = 1
FILE_CHANGED = 2

MATCH_ALL = 0
ONLY_FILES = 1
ONLY_FOLDERS = 2

ALLOW_RULES: Dict[Path, Rule] = {}
DENY_RULES: Dict[Path, Rule] = {}

with open("../../secrets.json", "r", encoding="utf-8") as fp:
    data = json.load(fp)

DROPBOX_TOKEN = data["access_token"]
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

def get_file_change_status(file: Path, destination: str, change_time: float, db_conn: Connection):
    db_change_time = get_change_time(db_conn, file, destination)
    if db_change_time is None:
        return FILE_MISSING
    elif db_change_time < change_time:
        return FILE_CHANGED

    return FILE_UNCHANGED

def has_element_changed(source: Path, destination: Destination, change_time: float, db_conn: Connection):
    if not destination.full_path.exists():
        return FILE_MISSING

    # If file is static type (images/videos), we only copy it once and never look
    # at whether it has changed
    if get_file_ext(source) in STATIC_FILE_TYPES:
        return FILE_UNCHANGED

    # Look at change_time in database
    return get_file_change_status(source, destination.name, change_time, db_conn)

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
    destination_list = BACKUP_DESTINATIONS[path.drive]
    letter = path.drive[0]
    path_without_root = "/".join(path.parts[1:])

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

def create_root_directories(directories: Set[Path], dropbox: Dropbox, args: Namespace):
    local_directories = []
    remote_directories = []
    for root in directories:
        destinations = get_destinations(root, args.destination)
        for destination in destinations:
            if destination.remote:
                remote_directories.append(destination.format_path())
            else:
                local_directories.append(destination)

    # Create missing local directories
    for directory in local_directories:
        if not directory.full_path.exists():
            os.makedirs(str(directory.format_path()))

    if remote_directories:
        # Create missing remote directories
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

def _copy_file_in_chunks(file: Path, destination: Destination, file_size: int, dropbox: Dropbox):
    logger.debug(f"Starting upload of {file}")
    with file.open("rb") as fp:
        session: UploadSessionStartResult = dropbox.files_upload_session_start(fp.read(DROPBOX_CHUNK_SIZE))
        offset = fp.tell()
        while True:
            bytes_to_add = fp.read(DROPBOX_CHUNK_SIZE)

            cursor = UploadSessionCursor(session.session_id, offset)

            if offset + len(bytes_to_add) < file_size:
                logger.debug(f"Adding {len(bytes_to_add)} bytes to {file}")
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

def process_file(file: Path, db_conn: Connection, dropbox: Dropbox, args: Namespace):
    destinations = get_destinations(file, args.destination)
    file_stat = file.stat()
    file_size = file_stat.st_size
    change_time = file_stat.st_mtime

    if args.no_copy:
        # Get the file's latest change time from the database and check
        # if the file has changed since then or isn't in the database
        change_status = FILE_UNCHANGED
        for _ in range(5):
            try:
                change_status = get_file_change_status(file, "Local", change_time, db_conn)
                break
            except OperationalError as exc:
                print(exc)
                sleep(0.5)

        return change_time, file_size, [change_status], []

    # Go through each destination drive and copy the file to it, if the file
    # has changed since last backup or if the file isn't at the destination
    change_statuses = []
    for destination in destinations:
        success = False
        for _ in range(5):
            try:
                change_status = FILE_MISSING

                if args.force_copy or (change_status := has_element_changed(file, destination, change_time, db_conn)):
                    if destination.remote:
                        copy_file_remote(file, destination, file_size, dropbox)
                    else:
                        if args.force_copy or change_status == FILE_CHANGED:
                            os.remove(str(destination))

                        copy_file_locally(file, destination)

                change_statuses.append(change_status)

                success = True
                break
            except (OSError, OperationalError) as exc:
                print(exc)
                sleep(0.5)

        if not success:
            change_statuses.append(None)

    return change_time, file_size, change_statuses, destinations

def worker_func(pipe: multiprocessing.connection.Connection, args: Namespace):
    with get_connection() as db_conn:
        with Dropbox(DROPBOX_TOKEN, timeout=1000) as dropbox:
            while True:
                file = pipe.recv()
                if file is None:
                    break

                change_time, file_size, change_statuses, destinations = process_file(file, db_conn, dropbox, args)
                pipe.send((file.as_posix(), change_time, file_size, change_statuses, destinations))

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

def print_progress(processed, num_new, num_changed, total_files, sizes_bytes, files_with_errors, num_skips):
    pct = (processed / total_files) * 100
    size_fmt = format_size(sizes_bytes)

    destination_desc = []
    for destination_name in num_new:
        new = num_new.get(destination_name, 0)
        changed = num_changed.get(destination_name, 0)
        skipped = num_skips.get(destination_name, 0)
        errors = len(files_with_errors.get(destination_name, []))

        copied = new + changed

        desc = (
            f"[{destination_name}: {errors} errors, copied {copied} ({new} new, "
            f"{changed} changed), {skipped} skipped]"
        )
        destination_desc.append(desc)

    print(
        f"Processed {processed}/{total_files} files ({pct:.2f}%) {size_fmt}. "
        f"{' - '.join(destination_desc)}...", end="\r"
    )

if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("-nc", "--no-copy", action="store_true", help="Don't copy, only calculate and save file stats.")
    parser.add_argument("-fc", "--force-copy", action="store_true", help="Force copy, even if file has not changed.")
    parser.add_argument("-l", "--list-files", action="store_true", help="List files that would be copied, but don't copy.")
    parser.add_argument("-d", "--destination", choices=("Local", "Dropbox"), default=None, help="Limit backup of files to either local or to remote destination.")
    args = parser.parse_args()

    # Setup some simple logging
    logger.add("../../log.log")

    time_start = time()

    # Read the file with rules for what to copy
    with open("../../paths.txt", "r", encoding="utf-8") as fp:
        parse_rules(reversed(fp.readlines()))

    print("Finding files to copy...")
    elements_to_copy = set()
    for path in ALLOW_RULES:
        elements_to_copy.update(get_elements_to_copy(path))

    files_to_copy = set()
    for element in elements_to_copy:
        print(f"Looking at {element}...", end="\r")
        files_in_folder = get_files_to_copy(element)
        flavor_text = f"Found {len(files_in_folder)} files" if files_in_folder else "Skipping..."
        print(f"Looking at {element}... {flavor_text}")
        files_to_copy.update(files_in_folder)

    unique_dirs = set()
    for file in files_to_copy:
        unique_dirs.add(file.parent if file.is_file() else file)

    unique_dirs = sorted(list(unique_dirs), key=lambda p: len(p.parts), reverse=True)
    directory_roots = set()
    for directory in unique_dirs:
        if directory.parent not in directory_roots and list(directory.glob("*")) != []:
            directory_roots.add(directory)

    # Create any missing directories at the destinations
    print("Creating missing folders...")
    with Dropbox(DROPBOX_TOKEN) as dropbox:
        create_root_directories(directory_roots, dropbox, args)

    # Sort files by name
    files_to_copy = sorted(files_to_copy, key=lambda f: f.as_posix(), reverse=True)

    if args.list_files:
        for path in unique_dirs:
            print(path)

        print("=" * 20, "Allow rules", "=" * 20)
        for path in ALLOW_RULES:
            print(f"{path}: {ALLOW_RULES[path]}")

        print("=" * 20, "Deny rules", "=" * 20)
        for path in DENY_RULES:
            print(f"{path}: {DENY_RULES[path]}")

        exit(0)

    # Copy all the files
    num_files = len(files_to_copy)
    if num_files == 0:
        logger.info("No files to copy, exiting...")
        exit(0)

    files_with_errors = {}
    processed = 0
    total_size = 0
    skipped_files = {}
    changed_files = {}
    new_files = {}

    num_processes = min(num_files, 16)
    pipes = []
    processes = []
    for _ in range(num_processes):
        conn_1, conn_2 = multiprocessing.Pipe()
        process = multiprocessing.Process(target=worker_func, args=(conn_2, args))
        process.start()

        file = files_to_copy.pop()

        conn_1.send(file)
        pipes.append(conn_1)
        processes.append(process)

    error = False
    with get_connection() as db_conn:
        try:
            while processed < num_files:
                for pipe in multiprocessing.connection.wait(pipes):
                    filename, change_time, file_size, statuses, destinations = pipe.recv()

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

                        if destination.name not in skipped_files:
                            skipped_files[destination.name] = 0

                        if status:
                            if status == FILE_CHANGED:
                                changed_files[destination.name] += 1
                            elif status == FILE_MISSING:
                                new_files[destination.name] += 1
                            try:
                                save_change_time(db_conn, filename, destination.name, change_time, status == FILE_CHANGED)
                            except IntegrityError as exc:
                                pass
                        else: # If file is unchanged, skip it
                            skipped_files[destination.name] += 1

                    # Send new file to process
                    if files_to_copy:
                        file = files_to_copy.pop()
                        pipe.send(file)

                    print_progress(processed, new_files, changed_files, num_files, total_size, files_with_errors, skipped_files)

        except Exception:
            error = True
            logger.exception("Exception during copying!")

        finally:
            db_conn.commit()
            for pipe in pipes:
                pipe.send(None)

    print_progress(processed, new_files, changed_files, num_files, total_size, files_with_errors, skipped_files)
    while any(p.is_alive() for p in processes):
        sleep(0.1)

    size_fmt = format_size(total_size)
    all_changed_files = sum(files for files in changed_files.values())
    all_new_files = sum(files for files in new_files.values())
    logger.info(f"Successfully processed {num_files} files, copied {all_changed_files + all_new_files} ({size_fmt}) in {time() - time_start:.2f} seconds.")
    for destination in files_with_errors:
        if files_with_errors[destination]:
            logger.warning(f"The following {len(files_with_errors[destination])} files could not be copied for destination '{destination}':")
            for file in files_with_errors[destination]:
                print("-", file)

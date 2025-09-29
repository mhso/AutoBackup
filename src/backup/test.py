from pathlib import Path
from dropbox import Dropbox

from main import copy_file_remote, get_destinations, DROPBOX_TOKEN

test_file_big = "C:/Users/m_hoo/Videos/ArcaneReviewEp3.mp4"

with Dropbox(DROPBOX_TOKEN) as dropbox:
    file = Path(test_file_big)
    destination = get_destinations(file)[1]
    copy_file_remote(file, destination, file.stat().st_size, dropbox)

from argparse import ArgumentParser
from os import path, set_blocking
from datetime import datetime
from time import sleep
from sys import stdin, stderr
from subprocess import Popen, PIPE

POLLING_INTERVAL = 10 # Poll every 10 seconds
IDLE_TIMEOUT = 60 * 10 # Run after 10 minutes of inactivity
FIXED_RUN_TIMESTAMPS = [datetime.now().replace(hour=22, minute=30)] # Run at fixed intervals as well

def run_backup():
    with Popen(["/usr/bin/bash", f"{path.dirname(__file__)}/run.sh"], stderr=PIPE) as p:
        output, err = p.communicate()
        if output:
            print("Run stdout:", output, file=stderr)
        if err:
            print("Run stderr:", err, file=stderr)

def start_swayidle():
    Popen(["swayidle", "timeout", str(IDLE_TIMEOUT), f"{path.dirname(__file__)}/run.sh"])

if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("-i", "--idle", action="store_true")
    args = parser.parse_args()

    if args.idle:
        start_swayidle()

    set_blocking(stdin.fileno(), False)

    while True:
        run_forced = False
        run_scheduled = False

        # Check if there is user input forcing us to do a backup
        try:
            inp = stdin.read()
            if inp and inp.strip() == "run_backup":
                run_forced = True
        except Exception:
            pass

        # Check if it's time to run a schedule backup
        if not run_forced:
            now = datetime.now()
            for scheduled_time in FIXED_RUN_TIMESTAMPS:
                if now.hour == scheduled_time.hour and now.minute == scheduled_time.minute:
                    run_scheduled = True
                    break

        if run_forced or run_scheduled:
            if run_forced:
                status = "user triggered backup"
            elif run_scheduled:
                status = "scheduled backup"

            print(f"Running {status}...", file=stderr)
            run_backup()

        sleep(POLLING_INTERVAL)

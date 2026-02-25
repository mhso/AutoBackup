from os import path, set_blocking
from datetime import datetime
from time import time, sleep
from sys import stdin, stderr
from subprocess import Popen, PIPE

POLLING_INTERVAL = 10 # Poll every 10 seconds
FIXED_RUN_TIMESTAMPS = [datetime.now().replace(hour=22, minute=30)] # Run at fixed intervals as well
IDLE_TIMEOUT_SECS = 60 * 10 # Run backup after idling for 10 minutes
BACKUP_COOLDOWN_SECS = 60 * 20 # Run at most once every 20 minutes

check_idle_command = [
    "gdbus",
    "call",
    "--session",
    "--dest",
    "org.gnome.Shell",
    "--object-path",
    "/org/gnome/Mutter/IdleMonitor/Core",
    "--method",
    "org.gnome.Mutter.IdleMonitor.GetIdletime",
]

def get_idle_time_secs():
    with Popen(check_idle_command, stdout=PIPE, stderr=PIPE, text=True, universal_newlines=True) as p:
        output, err = p.communicate()
        if err:
            print("Could not contact gbus (probably), error:", err, file=stderr)
            return None

        return int(output.strip().removeprefix("(uint64").removesuffix(",)")) / 1000

def run_backup():
    with Popen(["/usr/bin/bash", f"{path.dirname(__file__)}/run.sh"], stderr=PIPE) as p:
        output, err = p.communicate()
        if output:
            print(output, file=stderr)
        if err:
           print(err, file=stderr)

if __name__ == "__main__":
    latest_backup = 0
    idle_already_run = False

    set_blocking(stdin.fileno(), False)

    while True:
        if time() - latest_backup > BACKUP_COOLDOWN_SECS:
            run_forced = False
            run_scheduled = False
            run_idle = False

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

                # Check if we have idled long enough to run an unscheduled backup
                if not run_scheduled:
                    idle_time = get_idle_time_secs()
                    if idle_time is None:
                        exit(1)

                    run_idle = idle_time > IDLE_TIMEOUT_SECS
                    if idle_already_run and not run_idle:
                        idle_already_run = False

            if (run_forced or run_scheduled or run_idle) and not idle_already_run:
                if run_idle:
                    idle_already_run = True

                if run_forced:
                    status = "user triggered backup"
                elif run_scheduled:
                    status = "scheduled backup"
                else:
                    status = "backup due to idling"

                print(f"Running {status}...", file=stderr)
                run_backup()
                latest_backup = time()

        sleep(POLLING_INTERVAL)

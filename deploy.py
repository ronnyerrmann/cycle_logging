import argparse
from datetime import datetime, timezone
import os
import subprocess
import time

DOCKER_BINS = ["/usr/bin/docker", "/snap/bin/docker"]
SETTINGS_FOLDERS = [
    "/home/ronny/Documents/Scripts/cycle_logging",                      # Test Production locally
    "/home/roghurt/Ronny_IP330S_home/Documents/Scripts/cycle_logging",  # Production
    "/home/roghurt/cycle_logging_tmp/",     # Test production
]
PHOTO_FOLDERS = [       # The links to images are created in the static files images/ folder through store_files_in_static_folder
    "/home/ronny/Pictures/",                        # Test Production locally
    "/home/roghurt/Ronny_IP330S_home/Pictures/",     # Production
]
TILES_FOLDERS = [
    "/mnt/backup500/srtm/tiles/",     # Test Production
    "/home/roghurt/srtm/tiles/",  # Production
]
CYCLE_BASE_PATH = "cycle_logging"
CONTAINER_NAME = "cycle_log"
CONTAINER_NAME_NEW = "cycle_log_new"
PROD_PORT = 8314                # public port: nginx inside the active container listens on it (published on host)
NEW_PORT = 18314                # host port of the new container while it imports data
GUNICORN_PORT = 8315            # gunicorn listens on it inside a container; its nginx proxies to it
# The last line of the container's startup log once the data import finished (logged at the end of
# background.BackgroundThread.load_data_if_new). The Dockerfile writes the log to /cycle_logging/docker_run.log
IMPORT_DONE_MARKER = "cycle.background INFO Finished loading data"
STARTUP_LOG = "docker_run.log"
IMPORT_TIMEOUT_S = 6 * 3600
STARTUP_TIMEOUT_S = 5 * 60
POLL_INTERVAL_S = 5
# A hanging request (e.g. nginx waiting on a starting gunicorn) must not block the deploy forever
REQUEST_TIMEOUT_S = 20

BASE_PATH = os.getcwd()

SETTINGS_FOLDER = 'dummy'
PHOTO_FOLDER = 'dummy'
TILES_FOLDER = 'dummy'
for SETTINGS_FOLDER in SETTINGS_FOLDERS:
    DATABASE_BACKUP_FOLDER = os.path.join(SETTINGS_FOLDER, "cycle_django", "backup_database")
    if os.path.isfile(os.path.join(DATABASE_BACKUP_FOLDER, "CycleRides_dump.json.gz")):
        break
else:
    print(f"No database dump found in SETTINGS_FOLDERS, will use {SETTINGS_FOLDER} for settings")

for PHOTO_FOLDER in PHOTO_FOLDERS:
    if os.path.isdir(PHOTO_FOLDER):
        break
else:
    print(f"No Folder for Photos, will use {PHOTO_FOLDER} for settings")

for TILES_FOLDER in TILES_FOLDERS:
    if os.path.isdir(TILES_FOLDER):
        break
else:
    print(f"No Folder for Tiles, will use {TILES_FOLDER} for settings")

for docker_bin in DOCKER_BINS:
    if os.path.isfile(docker_bin):
        break
else:
    print(f"No docker found in DOCKER_BINS: {DOCKER_BINS}, will use just 'docker'")
    docker_bin = "docker"

# Using a new path for each deployment means that old data is removed from db file each time
cycle_path = CYCLE_BASE_PATH + "_" + datetime.today().strftime("%Y_%m_%d")


def run_subprocess(cmd, **kwargs):
    """ Runs a command and prints it.
    Everything runs through here, so tests can replace subprocess without touching the real module """
    print("Run command: " + " ".join(cmd), flush=True)
    return subprocess.run(cmd, **kwargs)


def container_running(name):
    result = run_subprocess([docker_bin, "inspect", "-f", "{{.State.Running}}", name], capture_output=True, text=True)
    return result.returncode == 0 and result.stdout.strip() == "true"


def container_ready(container, timeout=STARTUP_TIMEOUT_S):
    """ The server in the container answers a request: the nginx in the container (listening on PROD_PORT
    inside the container) proxies to its own gunicorn, whatever host port the container is published on.
    The request has its own (short) timeout so a hanging request doesn't block the deploy """
    deadline = time.time() + timeout
    while True:
        if not container_running(container):
            return False
        request_timeout = max(1, min(REQUEST_TIMEOUT_S, int(deadline - time.time())))
        # The image has no curl/wget, python is installed: urllib with a timeout
        probe = (f"import urllib.request; urllib.request.urlopen('http://127.0.0.1:{PROD_PORT}/', "
                 f"timeout={request_timeout})")
        try:
            result = run_subprocess([docker_bin, "exec", container, "python", "-c", probe],
                                    capture_output=True, text=True, timeout=request_timeout + 10)
        except subprocess.TimeoutExpired:
            result = None
        if result is not None and result.returncode == 0:
            return True
        if time.time() >= deadline:
            return False
        time.sleep(POLL_INTERVAL_S)


def data_import_done(container, timeout=IMPORT_TIMEOUT_S):
    """ Waits until the data import at the start of the container has finished: the last line of the startup
    log is the one about loading the PhotoData dump. Returns False on timeout or when the container stops """
    deadline = time.time() + timeout
    while True:
        if not container_running(container):
            return False
        try:
            result = run_subprocess([docker_bin, "exec", container, "tail", "-n", "1",
                                     f"/{CYCLE_BASE_PATH}/{STARTUP_LOG}"],
                                    capture_output=True, text=True, timeout=REQUEST_TIMEOUT_S + 10)
        except subprocess.TimeoutExpired:
            result = None
        if result is not None and result.returncode == 0 and result.stdout.strip().endswith(IMPORT_DONE_MARKER):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(POLL_INTERVAL_S)


def stop_container(name):
    run_subprocess([docker_bin, "kill", name])
    run_subprocess([docker_bin, "rm", name])


def remove_container_if_exists(name):
    """ Removes a container if there is one, running or not """
    run_subprocess([docker_bin, "rm", "-f", name], capture_output=True, text=True)


def write_startup_script():
    cmds = ["cp -rp /cycle_logging/* .",    # work in /cycle_django_int
            # don't use mv or rm in the original folder, as DATABASE_BACKUP_FOLDER is linked inside
            "cd cycle_django/",
            "ln -s /load_db_dump_at_startup",
            # Pictures are linked in background.py:do_first_startup_tasks
            "python manage.py makemigrations",
            "python manage.py migrate",
            "python manage.py collectstatic --noinput",
            f"gunicorn cycle_django.wsgi -b 0.0.0.0:{GUNICORN_PORT} --timeout 120",
            "sleep 3600",       # allow debugging if something else crashes
            ]
    with open(os.path.join("cycle_django", "docker_startup.sh"), "w") as f:
        f.write("#!/bin/bash\n")
        for cmd in cmds:
            f.write(f"echo 'Run command inside: {cmd}'\n{cmd}\n")


def docker_run_cmd(docker_tag, host_port=PROD_PORT, name=CONTAINER_NAME, expose_gunicorn=False):
    """ Runs the container: nginx listens on PROD_PORT inside it (and proxies to gunicorn on 8315 in the same
    container). The nginx port is published on the host as `host_port`. For the new container while the old
    one is still active, gunicorn is published on the host as `host_port` instead (see start_new_container) """
    port_mapping = f"{host_port}:{GUNICORN_PORT}" if expose_gunicorn else f"{host_port}:{PROD_PORT}"
    # Mount . to /cycle_logging in the container
    return [docker_bin, "run", "--detach",
            "-e", "IS_PRODUCTION=True",
            "-v", f"{os.path.abspath('.')}:/{CYCLE_BASE_PATH}",
            "-v", f"{os.path.abspath(SETTINGS_FOLDER)}:/cycle_setup",        # listen to changes in this folder
            "-v", f"{os.path.abspath(DATABASE_BACKUP_FOLDER)}:/load_db_dump_at_startup",
            "-v", f"{os.path.abspath(PHOTO_FOLDER)}:/Pictures:ro",           # Readonly photo folder
            "-v", f"{os.path.abspath(TILES_FOLDER)}:/Tiles:ro",              # Readonly Tiles folder
            # need to mount SRTM data and set the environment variable to it
            "-p", port_mapping,
            "--name", name,
            docker_tag]


def build_image(docker_tag):
    cmd = [docker_bin, "build", "--tag", docker_tag, "."]
    run_subprocess(cmd)


def git_head():
    """ The commit checked out in the current (deploy) folder """
    result = run_subprocess(["git", "rev-parse", "HEAD"], capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def running_container_commit():
    """ The commit the running container was started with. The container runs from its own (previous)
    install folder, mounted as /cycle_logging in the container. The image has no git, so HEAD is read from
    .git/HEAD + the ref file with python """
    probe = ("import os\n"
             "p = '/cycle_logging/.git'\n"
             "head = open(os.path.join(p, 'HEAD')).read().strip()\n"
             "ref = head.split(' ', 1)[1] if head.startswith('ref: ') else None\n"
             "print(open(os.path.join(p, ref)).read().strip() if ref else head)")
    result = run_subprocess([docker_bin, "exec", CONTAINER_NAME, "python", "-c", probe],
                            capture_output=True, text=True)
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def checkout_branch(branch, new):
    """ Fetches (except on a fresh clone) and checks out the branch at origin.
    Returns whether there is a new commit compared to the running container (a fresh clone always counts
    as new, and so does a new commit when no container is running or its commit is unknown) """
    if not new:
        container_commit = running_container_commit() if container_running(CONTAINER_NAME) else None
        run_subprocess(["git", "fetch", "origin"])
    else:
        container_commit = None
    run_subprocess(["git", "checkout", branch])
    if not new:
        run_subprocess(["git", "reset", "--hard", f"origin/{branch}"])
    if container_commit is None:
        return True
    current_commit = git_head()
    return current_commit is None or current_commit != container_commit


def start_container(docker_tag, host_port=PROD_PORT, name=CONTAINER_NAME):
    return run_subprocess(docker_run_cmd(docker_tag, host_port, name))


def start_new_container(docker_tag):
    """ Starts the new container on NEW_PORT (its gunicorn published there, so nothing collides with the old
    container and the public port stays untouched while the data is imported). A leftover new container is
    removed first """
    remove_container_if_exists(CONTAINER_NAME_NEW)
    return run_subprocess(docker_run_cmd(docker_tag, NEW_PORT, CONTAINER_NAME_NEW, expose_gunicorn=True))


def swap_to_new_container(docker_tag, timeout_import=IMPORT_TIMEOUT_S):
    """ Waits until the new container (started on NEW_PORT) has finished the data import and answers requests,
    then switches the public port over to the new image and stops the old container. If the new container
    doesn't get ready, the old one stays untouched. Returns whether the switch happened. """
    if not data_import_done(CONTAINER_NAME_NEW, timeout_import):
        print("New container did not finish the data import (in time); keeping the old container", flush=True)
        stop_container(CONTAINER_NAME_NEW)
        return False
    if not container_ready(CONTAINER_NAME_NEW):
        print("New container does not answer requests; keeping the old container", flush=True)
        stop_container(CONTAINER_NAME_NEW)
        return False
    remove_container_if_exists(CONTAINER_NAME_NEW)
    stop_container(CONTAINER_NAME)
    remove_container_if_exists(CONTAINER_NAME)
    start_container(docker_tag)
    return True


def last_image_tag():
    result = run_subprocess([docker_bin, "images", "--format", "{{.Repository}}:{{.Tag}}", "--filter",
                             "reference=cycle_django_*"], capture_output=True, text=True)
    tags = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not tags:
        return None
    return sorted(tags)[-1].split(":", 1)[-1]


def start_if_not_running():
    """ Without a new commit: only checks whether a container is running and starts the last image
    otherwise. Returns whether a container had to be started """
    if container_running(CONTAINER_NAME):
        print("Container is running, nothing to do", flush=True)
        return False
    docker_tag = last_image_tag()
    if not docker_tag:
        print("No container running and no image to start", flush=True)
        return False
    print("Container is not running, starting it", flush=True)
    remove_container_if_exists(CONTAINER_NAME)
    remove_container_if_exists(CONTAINER_NAME_NEW)
    start_container(docker_tag)
    return True


def clean_old_install_folders():
    os.chdir(BASE_PATH)
    install_folders = [folder for folder in os.listdir(".") if folder.startswith(CYCLE_BASE_PATH)]
    # Delete all but the last two folders
    if len(install_folders) > 2:
        install_folders.sort()
        folders_to_delete = install_folders[:-2]
        cmd = ["rm", "-rf"]
        for folder in folders_to_delete:
            cmd += [folder]
        run_subprocess(cmd)


def deploy(branch, new):
    has_new_commit = checkout_branch(branch, new) if not new else True
    if not has_new_commit:
        print("No new commit on the branch: only check the container", flush=True)
        start_if_not_running()
        return

    docker_tag = f"cycle_django_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"
    build_image(docker_tag)
    write_startup_script()
    if not container_running(CONTAINER_NAME):
        remove_container_if_exists(CONTAINER_NAME)
        remove_container_if_exists(CONTAINER_NAME_NEW)
        start_container(docker_tag)
        clean_old_install_folders()
        return
    start_new_container(docker_tag)
    if swap_to_new_container(docker_tag):
        clean_old_install_folders()


def main():
    parser = argparse.ArgumentParser(description="Deploy to Production")
    parser.add_argument("-b", "--branch", help="Optional branch", default="main")
    args = parser.parse_args()

    new = not os.path.exists(cycle_path)
    if new:
        cmd = ["git", "clone", f"https://github.com/ronnyerrmann/{CYCLE_BASE_PATH}.git"]
        run_subprocess(cmd)
        cmd = ["mv", CYCLE_BASE_PATH, cycle_path]
        run_subprocess(cmd)
    os.chdir(cycle_path)
    deploy(args.branch, new)


if __name__ == "__main__":
    main()

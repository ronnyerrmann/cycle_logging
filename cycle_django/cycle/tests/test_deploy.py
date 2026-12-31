import os
import tempfile
import types
import unittest
from datetime import datetime

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
DEPLOY_PATH = os.path.join(REPO_ROOT, "deploy.py")


def read_deploy_source():
    with open(DEPLOY_PATH) as f:
        return f.read()


class FakeResult:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeRun:
    """ Replaces run_subprocess inside the deploy module: records all commands and answers captures """

    def __init__(self, results=None, on_command=None):
        self.results = list(results or [])
        self.printed = []
        self.captured = []
        self.all = []
        self.on_command = on_command

    def __call__(self, cmd, **kwargs):
        self.all.append(cmd)
        if kwargs.get("capture_output"):
            self.captured.append(cmd)
        else:
            self.printed.append(cmd)
        if self.on_command is not None:
            self.on_command(cmd, kwargs)
        if kwargs.get("capture_output"):
            if self.results:
                return self.results.pop(0) if len(self.results) > 1 else self.results[0]
            return FakeResult(1, "", "")
        return FakeResult(0, "", "")


class DeployBase(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = self.tmp.name
        old_cwd = os.getcwd()
        self.addCleanup(os.chdir, old_cwd)
        os.chdir(self.base)

    def paths(self):
        settings = os.path.join(self.base, "settings")
        photos = os.path.join(self.base, "photos")
        tiles = os.path.join(self.base, "tiles")
        docker = os.path.join(self.base, "docker")
        os.makedirs(os.path.join(settings, "cycle_django", "backup_database"), exist_ok=True)
        os.makedirs(photos, exist_ok=True)
        os.makedirs(tiles, exist_ok=True)
        os.makedirs(os.path.join(self.base, "cycle_django"), exist_ok=True)
        return {
            "DOCKER_BINS = [": f'DOCKER_BINS = ["{docker}"]\n_UNUSED_DOCKER_BINS = [',
            "SETTINGS_FOLDERS = [": f'SETTINGS_FOLDERS = ["{settings}"]\n_UNUSED_SETTINGS_FOLDERS = [',
            "PHOTO_FOLDERS = [": f'PHOTO_FOLDERS = ["{photos}"]\n_UNUSED_PHOTO_FOLDERS = [',
            "TILES_FOLDERS = [": f'TILES_FOLDERS = ["{tiles}"]\n_UNUSED_TILES_FOLDERS = [',
        }

    def setup_deploy(self, results=None, on_command=None, ready=None, import_done=None,
                     old_running=True, new_running=False, new_commit=True,
                     container_commit=None, current_commit=None):
        """ Loads the definitions of deploy.py as a module with a fake subprocess and docker state """
        source = read_deploy_source()
        cut = source.index("def main():")
        source = "import sys\n" + source[:cut]
        for old, new in self.paths().items():
            source = source.replace(old, new)
        module = types.ModuleType("deploy_under_test")
        exec(compile(source, DEPLOY_PATH, "exec"), module.__dict__)
        module._real_run_subprocess = module.run_subprocess
        module._real_container_commit = module.running_container_commit
        fake = FakeRun(results, on_command)
        module.run_subprocess = fake
        module.POLL_INTERVAL_S = 0
        state = {"old": old_running, "new": new_running}

        def fake_container_running(name):
            if name == module.CONTAINER_NAME:
                return state["old"]
            if name == module.CONTAINER_NAME_NEW:
                return state["new"]
            return False

        module.container_running = fake_container_running
        module._real_import_done = module.data_import_done
        module._real_container_ready = module.container_ready
        module.container_ready = ready if ready is not None else (lambda container, timeout=None: True)
        module.data_import_done = import_done if import_done is not None else (lambda container, timeout=None: True)
        module._fake = fake
        module._state = state
        module._new_commit = new_commit
        # deploy() compares git_head() with the running container's commit
        default_container_commit = "abc123" if new_commit is False else "000000"
        default_current_commit = "abc123" if new_commit is False else "ffffff"
        module.running_container_commit = lambda: (container_commit if container_commit is not None
                                                  else (default_container_commit if old_running else None))
        module.git_head = lambda: (current_commit if current_commit is not None else default_current_commit)
        return module

    def cmds(self, module):
        return module._fake.printed

    def all_cmds(self, module):
        """ All docker commands in the order they were sent, printed and captured """
        return module._fake.all


class TestNoNewCommit(DeployBase):

    def test_running_container_not_touched(self):
        module = self.setup_deploy(new_commit=False, old_running=True)
        module.deploy("main", new=False)
        cmds = self.cmds(module)
        self.assertFalse(any(len(c) > 1 and c[1] in ("build", "run", "kill", "rename") for c in cmds))

    def test_stopped_container_builds_and_starts(self):
        # No running container: its commit is unknown -> a new image is built and started
        module = self.setup_deploy(new_commit=False, old_running=False)
        module.deploy("main", new=False)
        cmds = self.cmds(module)
        runs = [c for c in cmds if len(c) > 1 and c[1] == "run"]
        self.assertEqual(1, len(runs))
        self.assertIn("8314:8314", runs[0])
        self.assertTrue(any(len(c) > 1 and c[1] == "build" for c in cmds))

    def test_starts_last_image_when_no_container_and_no_image_lookup(self):
        module = self.setup_deploy(new_commit=False, old_running=False,
                                   results=[FakeResult(0, "cycle_django:cycle_django_20260101_000000\n")])
        module.start_if_not_running()
        cmds = self.cmds(module)
        runs = [c for c in cmds if len(c) > 1 and c[1] == "run"]
        self.assertEqual(1, len(runs))
        self.assertIn("cycle_django_20260101_000000", runs[0])

    def test_starts_nothing_without_image(self):
        module = self.setup_deploy(new_commit=False, old_running=False, results=[FakeResult(0, "")])
        module.start_if_not_running()
        self.assertFalse(any(len(c) > 1 and c[1] == "run" for c in self.cmds(module)))


class TestNewCommit(DeployBase):

    def test_new_container_started_and_waited_before_swap(self):
        module = self.setup_deploy(new_commit=True, old_running=True)
        module.deploy("main", new=False)
        cmds = self.cmds(module)
        build = next(c for c in cmds if len(c) > 1 and c[1] == "build")
        tag = build[build.index("--tag") + 1]
        self.assertRegex(tag, r"^cycle_django_\d{8}_\d{6}$")

        runs = [c for c in cmds if len(c) > 1 and c[1] == "run"]
        # the new container on NEW_PORT first, then the production container after the switch
        self.assertEqual(2, len(runs))
        new_run, prod_run = runs
        self.assertIn("cycle_log_new", new_run)
        self.assertIn("18314:8315", new_run)       # gunicorn of the new container published on NEW_PORT
        self.assertIn(tag, new_run)
        self.assertIn("cycle_log", prod_run)
        self.assertIn("8314:8314", prod_run)
        self.assertIn(tag, prod_run)

        # The swap (2C): new temporary container removed, old stopped/removed, new image started on the public port
        order = []
        for c in self.all_cmds(module):
            if "cycle_log_new" in c and c[1] == "run":
                order.append("run_new")
            elif "cyc" and "cycle_log" in c and len(c) > 2 and c[1] == "kill" and c[-1] == "cycle_log":
                order.append("stop_old")
            elif "cycle_log_new" in c and len(c) > 2 and c[1] == "rm":
                order.append("rm_new")
            elif "cycle_log" in c and c[1] == "run" and "cycle_log_new" not in c:
                order.append("start_prod")
        # (the initial rm_new removes a leftover container of an earlier failed deploy)
        self.assertEqual(["rm_new", "run_new", "rm_new", "stop_old", "start_prod"], order)
        # the new container was removed and re-created from the image on the public port (2C)
        self.assertFalse(any("rename" in c for c in cmds if len(c) > 1))

    def test_old_container_kept_when_import_does_not_finish(self):
        module = self.setup_deploy(new_commit=True, old_running=True,
                                   import_done=lambda container, timeout=None: False)
        module.deploy("main", new=False)
        cmds = self.cmds(module)
        # the new container was removed again
        self.assertTrue(any(len(c) > 2 and c[1] == "kill" and c[-1] == "cycle_log_new" for c in cmds))
        # the old container was not stopped, no production container started
        self.assertFalse(any(len(c) > 2 and c[1] == "kill" and c[-1] == "cycle_log" for c in cmds))
        self.assertEqual(1, sum(1 for c in cmds if len(c) > 1 and c[1] == "run"))

    def test_old_container_kept_when_new_not_ready(self):
        module = self.setup_deploy(new_commit=True, old_running=True,
                                   ready=lambda container, timeout=None: False)
        module.deploy("main", new=False)
        cmds = self.cmds(module)
        self.assertFalse(any(len(c) > 2 and c[1] == "kill" and c[-1] == "cycle_log" for c in cmds))
        self.assertEqual(1, sum(1 for c in cmds if len(c) > 1 and c[1] == "run"))

    def test_swap_starts_production_container_with_new_image(self):
        module = self.setup_deploy(new_commit=True, old_running=True,
                                   results=[FakeResult(0, "cycle_django_20260101_120000\n")])
        module.deploy("main", new=False)
        cmds = self.cmds(module)
        prod_run = [c for c in cmds if len(c) > 1 and c[1] == "run" and "cycle_log" in c][-1]
        self.assertNotIn("cycle_log_new", prod_run)
        self.assertTrue(cmd_has_option(prod_run, "-p", "8314:8314"))
        new_run = [c for c in cmds if len(c) > 1 and c[1] == "run" and "cycle_log_new" in c][0]
        self.assertEqual(new_run[-1], prod_run[-1])     # same (new) image tag

    def test_first_start_without_old_container(self):
        module = self.setup_deploy(new_commit=True, old_running=False)
        module.deploy("main", new=True)
        cmds = self.cmds(module)
        runs = [c for c in cmds if len(c) > 1 and c[1] == "run"]
        self.assertEqual(1, len(runs))
        self.assertIn("8314:8314", runs[0])
        self.assertIn("cycle_log", runs[0])
        self.assertFalse(any(len(c) > 1 and c[1] == "kill" for c in cmds))

    def test_clean_old_install_folders(self):
        for i in range(4):
            os.makedirs(os.path.join(self.base, f"cycle_logging_2026_01_0{i + 1}"))
        os.makedirs(os.path.join(self.base, "cycle_logging_" + datetime.today().strftime("%Y_%m_%d")))
        os.makedirs(os.path.join(self.base, "unrelated"))
        module = self.setup_deploy(new_commit=True, old_running=True)
        module.deploy("main", new=False)
        rm_cmds = [c for c in self.cmds(module) if c[:2] == ["rm", "-rf"]]
        self.assertEqual(1, len(rm_cmds))
        self.assertNotIn("unrelated", rm_cmds[0])
        self.assertNotIn("cycle_logging_" + datetime.today().strftime("%Y_%m_%d"), rm_cmds[0])

    def test_failed_swap_keeps_install_folders(self):
        for i in range(4):
            os.makedirs(os.path.join(self.base, f"cycle_logging_2026_01_0{i + 1}"))
        module = self.setup_deploy(new_commit=True, old_running=True,
                                   import_done=lambda container, timeout=None: False)
        module.deploy("main", new=False)
        self.assertFalse(any(c[:2] == ["rm", "-rf"] for c in self.cmds(module)))


def cmd_has_option(cmd, option, value):
    for i, part in enumerate(cmd):
        if part == option and i + 1 < len(cmd) and cmd[i + 1] == value:
            return True
        if part == f"{option}={value}":
            return True
    return False


class TestHelpers(DeployBase):

    def test_data_import_done_waits_for_marker_as_last_line(self):
        module = self.setup_deploy()
        module.data_import_done = module._real_import_done
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            if len(calls) == 1:
                return FakeResult(0, "2026-01-01 cycle.backup INFO Loaded database dump CycleRides_dump.json.gz.\n")
            return FakeResult(0, "2026-01-01 cycle.background INFO Finished loading data\n")
        module.run_subprocess = run
        module.container_running = lambda name: True
        self.assertTrue(module.data_import_done("cycle_log_new", timeout=100))
        self.assertEqual(["cycle_log_new", "tail", "-n", "1", "/cycle_logging/docker_run.log"], calls[-1][2:])
        self.assertGreaterEqual(len(calls), 2)

    def test_data_import_done_false_when_container_stops(self):
        module = self.setup_deploy()
        module.data_import_done = module._real_import_done
        module.container_running = lambda name: False
        self.assertFalse(module.data_import_done("cycle_log_new", timeout=100))

    def test_data_import_done_requires_marker_as_last_line(self):
        # An earlier line from this startup is not enough: some output came after it
        module = self.setup_deploy()
        module.data_import_done = module._real_import_done
        lines = [
            "cycle.background INFO Finished loading data\n",
            "cycle.background INFO Finished loading data\nsome other output\n",
        ]

        def run(cmd, **kwargs):
            out = lines.pop(0) if len(lines) > 1 else lines[0]
            return FakeResult(0, out)
        module.run_subprocess = run
        module.container_running = lambda name: True
        self.assertTrue(module.data_import_done("cycle_log_new", timeout=100))
        self.assertEqual(1, len(lines))

    def test_data_import_done_timeout(self):
        module = self.setup_deploy()
        module.data_import_done = module._real_import_done
        module.run_subprocess = lambda cmd, **kwargs: FakeResult(0, "still importing\n")
        module.container_running = lambda name: True
        self.assertFalse(module.data_import_done("cycle_log_new", timeout=0))

    def test_startup_script_contents(self):
        module = self.setup_deploy()
        module.write_startup_script()
        with open(os.path.join(self.base, "cycle_django", "docker_startup.sh")) as f:
            content = f.read()
        self.assertTrue(content.startswith("#!/bin/bash\n"))
        self.assertIn("python manage.py makemigrations", content)
        self.assertIn("python manage.py migrate", content)
        self.assertIn("python manage.py collectstatic --noinput", content)
        self.assertIn("gunicorn cycle_django.wsgi -b 0.0.0.0:8315 --timeout 120", content)
        self.assertIn("sleep 3600", content)

    def test_run_subprocess_prints_and_passes_through(self):
        module = self.setup_deploy()
        seen = []
        module.run_subprocess = module._real_run_subprocess
        module.subprocess = types.SimpleNamespace(
            run=lambda cmd, **k: (seen.append((cmd, k)) or FakeResult(0, "out"))
        )
        output = []
        module.print = lambda *a, **k: output.append((a, k))
        out = module.run_subprocess(["echo", "hi"])
        self.assertEqual(["Run command: echo hi"], list(output[0][0]))
        self.assertEqual({"flush": True}, output[0][1])
        self.assertEqual((["echo", "hi"], {}), seen[0])
        self.assertEqual("out", out.stdout)
        output[:] = []
        module.run_subprocess(["echo", "hi"], capture_output=True)
        self.assertEqual([(("Run command: echo hi",), {'flush': True})], output)
        self.assertTrue(seen[-1][1]["capture_output"])

    def test_docker_run_cmd_mounts_and_ports(self):
        module = self.setup_deploy()
        cmd = module.docker_run_cmd("tag", 8314, "cycle_log")
        self.assertIn("tag", cmd)
        self.assertIn("-p", cmd)
        self.assertIn("8314:8314", cmd)
        self.assertTrue(any(a.endswith(":/cycle_logging") for a in cmd))
        self.assertTrue(any(a.endswith(":/cycle_setup") for a in cmd))
        self.assertTrue(any(a.endswith(":/load_db_dump_at_startup") for a in cmd))
        self.assertTrue(any(a.endswith(":/Pictures:ro") for a in cmd))
        self.assertTrue(any(a.endswith(":/Tiles:ro") for a in cmd))
        self.assertIn("IS_PRODUCTION=True", cmd)
        self.assertIn("--detach", cmd)

    def test_new_container_runs_gunicorn_port(self):
        module = self.setup_deploy()
        cmd = module.docker_run_cmd("tag", 18314, "cycle_log_new", expose_gunicorn=True)
        self.assertIn("18314:8315", cmd)
        self.assertIn("cycle_log_new", cmd)


class TestCommitComparison(DeployBase):
    """ "New" means the checked out commit differs from the commit of the running container """

    def _run(self, container_commit, current_commit, running=True, new=False):
        module = self.setup_deploy(container_commit=container_commit, current_commit=current_commit,
                                   old_running=running)
        calls = []
        real_run = module.run_subprocess

        def run(cmd, **k):
            calls.append(cmd)
            return real_run(cmd, **k)
        module.run_subprocess = run
        module.deploy("main", new)
        return module, calls

    def test_same_commit_as_running_container_is_not_new(self):
        module, calls = self._run("abc123", "abc123")
        cmds = self.cmds(module)
        self.assertFalse(any(len(c) > 1 and c[1] == "build" for c in cmds))
        self.assertFalse(any(len(c) > 1 and c[1] == "run" for c in cmds))
        self.assertFalse(any(len(c) > 1 and c[1] == "kill" for c in cmds))

    def test_same_commit_with_new_folder_is_not_new(self):
        # A fresh clone (e.g. after the folder of the running container was renamed): the running container
        # has the same commit -> no rebuild, no new container
        module = self.setup_deploy(container_commit="abc123", current_commit="abc123", old_running=True)
        module.deploy("main", new=True)
        cmds = self.cmds(module)
        self.assertFalse(any(len(c) > 1 and c[1] == "build" for c in cmds))
        self.assertFalse(any(len(c) > 1 and c[1] == "run" for c in cmds))

    def test_different_commit_than_running_container_is_new(self):
        module, calls = self._run("abc123", "def456")
        cmds = self.cmds(module)
        self.assertTrue(any(len(c) > 1 and c[1] == "build" for c in cmds))
        self.assertTrue(any(len(c) > 1 and c[1] == "run" for c in cmds))

    def test_no_running_container_counts_as_new(self):
        module, calls = self._run(None, "def456", running=False)
        cmds = self.cmds(module)
        self.assertTrue(any(len(c) > 1 and c[1] == "build" for c in cmds))

    def test_unknown_container_commit_counts_as_new(self):
        module, calls = self._run(None, "def456")
        cmds = self.cmds(module)
        # container runs, but its commit is unknown -> deploy to be safe
        self.assertTrue(any(len(c) > 1 and c[1] == "build" for c in cmds))

    def test_unknown_current_commit_counts_as_new(self):
        module, calls = self._run("abc123", None)
        cmds = self.cmds(module)
        self.assertTrue(any(len(c) > 1 and c[1] == "build" for c in cmds))

    def test_fetches_branch_before_checkout(self):
        module, calls = self._run("abc123", "abc123")
        self.assertIn(["git", "fetch", "origin"], calls)
        self.assertIn(["git", "checkout", "main"], calls)
        self.assertIn(["git", "reset", "--hard", "origin/main"], calls)

    def test_fresh_clone_does_not_fetch(self):
        module, calls = self._run("abc123", "abc123", new=True)
        self.assertNotIn(["git", "fetch", "origin"], calls)
        self.assertIn(["git", "checkout", "main"], calls)
        self.assertNotIn(["git", "reset", "--hard", "origin/main"], calls)

    def test_running_container_commit(self):
        module = self.setup_deploy()
        module.running_container_commit = module._real_container_commit
        module.run_subprocess = lambda cmd, **k: FakeResult(0, "abc123\n")
        self.assertEqual("abc123", module.running_container_commit())
        module.run_subprocess = lambda cmd, **k: FakeResult(1, "", "error")
        self.assertIsNone(module.running_container_commit())

    def test_running_container_commit_probe_is_valid_python(self):
        module = self.setup_deploy()
        module.running_container_commit = module._real_container_commit
        commands = []
        module.run_subprocess = lambda cmd, **k: (commands.append(cmd) or FakeResult(0, "abc\n"))
        module.running_container_commit()
        self.assertEqual(["docker", "exec", "cycle_log", "python", "-c"], commands[0][:5])
        probe = commands[0][5]
        self.assertIn(".git", probe)
        self.assertIn("HEAD", probe)
        compile(probe, "<probe>", "exec")
        self.assertNotIn("git ", probe)


class TestImportDoneMarkerMatchesBackground(DeployBase):
    """ The marker in deploy.py must match the log line of background.load_data_if_new """

    def test_marker_matches_background_logger_line(self):
        import re
        with open(os.path.join(REPO_ROOT, "cycle_django", "cycle", "background.py")) as f:
            background_source = f.read()
        with open(os.path.join(REPO_ROOT, "cycle_django", "cycle", "tests", "test_background.py")) as f:
            tests_source = f.read()
        # The logger name (log format is "%(name)s %(levelname)s %(message)s")
        self.assertIn('logger.info("Finished loading data")', background_source)
        module = self.setup_deploy()
        self.assertTrue(module.IMPORT_DONE_MARKER.endswith("cycle.background INFO Finished loading data"))


class TestNoRunCaptureLeft(DeployBase):

    def test_no_separate_run_capture_helper(self):
        module = self.setup_deploy()
        self.assertFalse(hasattr(module, "run_capture"))
        self.assertFalse(hasattr(module, "run_with_print"))


class TestContainerReady(DeployBase):

    def test_real_container_ready_checks_nginx_in_container(self):
        module = self.setup_deploy()
        module.container_ready = module._real_container_ready
        module.container_running = lambda name: True
        calls = []
        out = [FakeResult(1), FakeResult(0)]

        def run(cmd, **k):
            calls.append((cmd, k))
            return out.pop(0)
        module.run_subprocess = run
        self.assertTrue(module.container_ready("cycle_log_new", timeout=100))
        cmd, kwargs = calls[0]
        # The image has no curl/wget: python urllib makes the request (with a timeout)
        self.assertEqual(["docker", "exec", "cycle_log_new", "python", "-c"], cmd[:5])
        self.assertIn("urllib.request.urlopen('http://127.0.0.1:8314/'", cmd[5])
        self.assertIn("timeout=", cmd[5])
        self.assertIn("timeout", kwargs)
        # the first attempt failed, the second succeeded
        self.assertEqual(2, len(calls))

    def test_probe_script_is_valid_python_and_uses_no_missing_tools(self):
        # The image (python:3.12-slim) has no curl/wget/git: the probes must run with python only
        import subprocess
        import sys
        module = self.setup_deploy()
        module.container_ready = module._real_container_ready
        module.container_running = lambda name: True
        commands = []

        def run(cmd, **k):
            commands.append(cmd)
            return FakeResult(0)
        module.run_subprocess = run
        module.container_ready("cycle_log_new", timeout=100)
        self.assertEqual("python", commands[0][3])
        self.assertEqual("-c", commands[0][4])
        probe = commands[0][5]
        # only imports stdlib modules available in python itself
        self.assertIn("urllib.request", probe)
        self.assertNotIn("curl", probe)
        self.assertNotIn("wget", probe)
        # the script compiles and imports its module: a test for the script syntax (no server needed)
        compile(probe, "<probe>", "exec")
        # Run the same request logic against a closed port: must raise a URLError (not ImportError/SyntaxError)
        import socket
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
        sock.close()
        result = subprocess.run([sys.executable, "-c", probe.replace(":8314", f":{closed_port}")],
                                capture_output=True, text=True, timeout=30)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("URLError", result.stderr)

    def test_real_container_ready_timeout(self):
        module = self.setup_deploy()
        module.container_ready = module._real_container_ready
        module.container_running = lambda name: True
        module.run_subprocess = lambda cmd, **k: FakeResult(1)
        self.assertFalse(module.container_ready("cycle_log_new", timeout=0))

    def test_real_container_ready_hanging_request_does_not_block(self):
        # A request that hangs (subprocess.TimeoutExpired) counts as a failed attempt, the loop continues
        import subprocess as real_subprocess
        module = self.setup_deploy()
        module.container_ready = module._real_container_ready
        module.container_running = lambda name: True
        calls = []

        def run(cmd, **k):
            calls.append(cmd)
            if len(calls) == 1:
                raise real_subprocess.TimeoutExpired(cmd, k.get("timeout", 30))
            return FakeResult(0)
        module.run_subprocess = run
        self.assertTrue(module.container_ready("cycle_log_new", timeout=100))
        self.assertEqual(2, len(calls))
        # the subprocess call itself is bounded as well
        # (the fake receives the timeout in kwargs)

import os
import sys
import tempfile
import types
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
DEPLOY_PATH = os.path.join(REPO_ROOT, "deploy.py")


def read_deploy_source():
    with open(DEPLOY_PATH) as f:
        return f.read()


def prepare_source(source, substitutions=None):
    source = "import sys\n" + source
    # Don't parse the test runner's argv
    source = source.replace("args = parser.parse_args()", "args = parser.parse_args(sys.argv[1:])")
    for old, new in (substitutions or {}).items():
        source = source.replace(old, new)
    return source


def run_deploy(argv=("deploy.py",), cwd=None, substitutions=None):
    """ Executes deploy.py as a fresh module: subprocess.run, os.chdir and print are mocked,
    so nothing is cloned, built, deleted or chdir'ed to """
    source = read_deploy_source()
    for old, new in (substitutions or {}).items():
        source = source.replace(old, new)
    module = types.ModuleType("deploy_under_test")
    result = MagicMock()
    result.returncode = 0
    if cwd is not None:
        # deploy.py writes cycle_django/docker_startup.sh relative to the (not really changed) folder
        os.makedirs(os.path.join(cwd, "cycle_django"), exist_ok=True)
    else:
        # Don't write into the real repository
        source = source.replace(
            'with open(os.path.join("cycle_django", "docker_startup.sh"), "w") as f:',
            'with open(os.devnull, "w") as f:'
        )
    old_argv = sys.argv
    sys.argv = list(argv)
    try:
        if cwd is not None:
            os.chdir(cwd)
        with patch("subprocess.run", return_value=result) as run, \
                patch("os.chdir") as chdir, \
                patch("builtins.print") as printed:
            exec(compile(source, DEPLOY_PATH, "exec"), module.__dict__)
        module._run = run
        module._chdir = chdir
        module._printed = printed
        return module
    finally:
        sys.argv = old_argv


def isolate_paths(tmp, with_dump=False, with_dirs=False):
    settings = os.path.join(tmp, "settings")
    photos = os.path.join(tmp, "photos")
    tiles = os.path.join(tmp, "tiles")
    docker = os.path.join(tmp, "docker")
    if with_dump:
        os.makedirs(os.path.join(settings, "cycle_django", "backup_database"))
        open(os.path.join(settings, "cycle_django", "backup_database", "CycleRides_dump.json.gz"), "w").close()
    if with_dirs:
        os.makedirs(photos)
        os.makedirs(tiles)
        open(docker, "w").close()
    return {
        "DOCKER_BINS = [": f'DOCKER_BINS = ["{docker}"]\n_UNUSED_DOCKER_BINS = [',
        "SETTINGS_FOLDERS = [": f'SETTINGS_FOLDERS = ["{settings}"]\n_UNUSED_SETTINGS_FOLDERS = [',
        "PHOTO_FOLDERS = [": f'PHOTO_FOLDERS = ["{photos}"]\n_UNUSED_PHOTO_FOLDERS = [',
        "TILES_FOLDERS = [": f'TILES_FOLDERS = ["{tiles}"]\n_UNUSED_TILES_FOLDERS = [',
    }


def commands(module):
    return [call.args[0] for call in module._run.call_args_list]


class DeployTestCase(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        old_cwd = os.getcwd()
        self.addCleanup(os.chdir, old_cwd)
        os.chdir(self.tmp.name)

    def deploy(self, argv=("deploy.py",), with_dump=False, with_dirs=False, extra_substitutions=None):
        subs = isolate_paths(self.tmp.name, with_dump=with_dump, with_dirs=with_dirs)
        subs.update(extra_substitutions or {})
        return run_deploy(argv=argv, cwd=self.tmp.name, substitutions=subs)


class TestDeployInstall(DeployTestCase):

    def test_new_install_clones_and_checks_out_main(self):
        module = self.deploy()
        cmds = commands(module)
        self.assertEqual(["git", "clone", "https://github.com/ronnyerrmann/cycle_logging.git"], cmds[0])
        self.assertEqual(["mv", "cycle_logging", module.cycle_path], cmds[1])
        self.assertIn(["git", "checkout", "main"], cmds)
        self.assertNotIn(["git", "fetch", "origin"], cmds)
        self.assertFalse(any(c[:2] == ["git", "reset"] for c in cmds))

    def test_branch_argument(self):
        module = self.deploy(argv=("deploy.py", "-b", "feature"))
        cmds = commands(module)
        self.assertIn(["git", "checkout", "feature"], cmds)
        self.assertNotIn(["git", "checkout", "main"], cmds)

    def test_existing_install_fetches_and_resets(self):
        module = self.deploy()
        os.makedirs(os.path.join(self.tmp.name, module.cycle_path))
        module2 = self.deploy()
        cmds = commands(module2)
        self.assertEqual(["git", "fetch", "origin"], cmds[0])
        self.assertIn(["git", "checkout", "main"], cmds)
        self.assertIn(["git", "reset", "--hard", "origin/main"], cmds)
        self.assertFalse(any(c[:2] == ["git", "clone"] for c in cmds))
        self.assertFalse(any(c[:2] == ["mv", "cycle_logging"] for c in cmds))

    def test_existing_install_with_branch_resets_to_origin_branch(self):
        module = self.deploy()
        os.makedirs(os.path.join(self.tmp.name, module.cycle_path))
        module2 = self.deploy(argv=("deploy.py", "-b", "other"))
        cmds = commands(module2)
        self.assertIn(["git", "reset", "--hard", "origin/other"], cmds)

    def test_docker_build_kill_rm_and_run(self):
        module = self.deploy()
        cmds = commands(module)
        docker = module.docker_bin
        build = next(c for c in cmds if c[0] == docker and c[1] == "build")
        self.assertEqual(".", build[-1])
        tag = build[build.index("--tag") + 1]
        self.assertTrue(tag.startswith("cycle_django_"))
        self.assertIn([docker, "kill", "cycle_log"], cmds)
        self.assertIn([docker, "rm", "cycle_log"], cmds)
        kill_index = cmds.index([docker, "kill", "cycle_log"])
        rm_index = cmds.index([docker, "rm", "cycle_log"])
        run_index = next(i for i, c in enumerate(cmds) if len(c) > 1 and c[0] == docker and c[1] == "run")
        self.assertLess(kill_index, rm_index)
        self.assertLess(rm_index, run_index)
        docker_run = cmds[run_index]
        self.assertIn("--detach", docker_run)
        self.assertIn("IS_PRODUCTION=True", docker_run)
        self.assertIn(tag, docker_run)
        self.assertIn("cycle_log", docker_run)
        self.assertEqual(2, sum(1 for a in docker_run if a.endswith(":ro")))
        self.assertTrue(any(a.endswith(f":/{module.CYCLE_BASE_PATH}") for a in docker_run))
        self.assertTrue(any(a.endswith(":/cycle_setup") for a in docker_run))
        self.assertTrue(any(a.endswith(":/load_db_dump_at_startup") for a in docker_run))
        self.assertIn("8314:8314", docker_run)

    def test_docker_startup_script_written(self):
        written = {}

        class FakeFile:
            def write(self, data):
                written.setdefault("content", "")
                written["content"] += data

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        real_open = open

        def fake_open(path, *args, **kwargs):
            if str(path).endswith("docker_startup.sh"):
                written["path"] = str(path)
                written["mode"] = args[0] if args else None
                return FakeFile()
            return real_open(path, *args, **kwargs)

        p = patch("builtins.open", fake_open)
        p.start()
        self.addCleanup(p.stop)
        module = self.deploy()
        self.assertTrue(written["path"].endswith(os.path.join("cycle_django", "docker_startup.sh")))
        self.assertEqual("w", written["mode"])
        content = written["content"]
        self.assertTrue(content.startswith("#!/bin/bash\n"))
        self.assertIn("echo 'cd cycle_django/'\ncd cycle_django/\n", content)
        self.assertIn("python manage.py makemigrations", content)
        self.assertIn("python manage.py migrate", content)
        self.assertIn("python manage.py collectstatic --noinput", content)
        self.assertIn("gunicorn cycle_django.wsgi -b 0.0.0.0:8315 --timeout 120", content)
        self.assertIn("sleep 3600", content)
        self.assertIn("ln -s /load_db_dump_at_startup", content)
        self.assertIn("cp -rp /cycle_logging/* .", content)

    def test_clean_old_install_folders(self):
        for i in range(4):
            os.makedirs(os.path.join(self.tmp.name, f"cycle_logging_2026_01_0{i + 1}"))
        os.makedirs(os.path.join(self.tmp.name, "unrelated"))
        module = self.deploy()
        cmds = commands(module)
        rm_cmds = [c for c in cmds if c[:2] == ["rm", "-rf"]]
        self.assertEqual(1, len(rm_cmds))
        removed = sorted(rm_cmds[0][2:])
        self.assertIn(2, (len(removed), len(removed) + 1))     # at least all but 2 of the old (plus today's) folders
        self.assertNotIn(module.cycle_path, removed)
        self.assertNotIn("unrelated", removed)
        self.assertEqual(os.path.realpath(self.tmp.name), os.path.realpath(module.BASE_PATH))
        self.assertEqual(os.path.realpath(self.tmp.name), os.path.realpath(module._chdir.call_args_list[-1].args[0]))

    def test_two_or_fewer_install_folders_kept(self):
        os.makedirs(os.path.join(self.tmp.name, "cycle_logging_2026_01_01"))
        os.makedirs(os.path.join(self.tmp.name, "cycle_logging_2026_01_02"))
        module = self.deploy()
        cmds = commands(module)
        self.assertFalse(any(c[:2] == ["rm", "-rf"] for c in cmds))

    def test_cycle_path_contains_today(self):
        module = self.deploy()
        today = datetime.today()
        self.assertEqual("cycle_logging_" + today.strftime("%Y_%m_%d"), module.cycle_path)

    def test_docker_tag_contains_utc_time(self):
        module = self.deploy()
        cmds = commands(module)
        build = next(c for c in cmds if len(c) > 1 and c[1] == "build")
        tag = build[build.index("--tag") + 1]
        self.assertRegex(tag, r"^cycle_django_\d{8}_\d{6}$")

    def test_uses_first_existing_docker_bin(self):
        docker = os.path.join(self.tmp.name, "docker")
        open(docker, "w").close()
        module = self.deploy(extra_substitutions={
            "DOCKER_BINS = [": f'DOCKER_BINS = ["/does/not/exist", "{docker}", ',
        })
        self.assertEqual(docker, module.docker_bin)
        build = next(c for c in commands(module) if len(c) > 1 and c[1] == "build")
        self.assertEqual(docker, build[0])


class TestDeployProbes(DeployTestCase):

    def test_defaults_when_nothing_found(self):
        module = self.deploy(with_dump=False, with_dirs=False)
        # Falls back to the last (nonexistent) folder in each list: the substituted temp path
        self.assertEqual(os.path.join(self.tmp.name, "settings"), module.SETTINGS_FOLDER)
        self.assertEqual(os.path.join(self.tmp.name, "photos"), module.PHOTO_FOLDER)
        self.assertEqual(os.path.join(self.tmp.name, "tiles"), module.TILES_FOLDER)
        self.assertEqual("docker", module.docker_bin)
        self.assertEqual(
            os.path.join(module.SETTINGS_FOLDER, "cycle_django", "backup_database"), module.DATABASE_BACKUP_FOLDER
        )
        printed = "".join(str(c.args[0]) for c in module._printed.call_args_list)
        self.assertIn("No database dump found", printed)
        self.assertIn("No Folder for Photos", printed)
        self.assertIn("No Folder for Tiles", printed)
        self.assertIn("No docker found", printed)

    def test_found_paths_used_without_warnings(self):
        module = self.deploy(with_dump=True, with_dirs=True)
        tmp = self.tmp.name
        self.assertEqual(os.path.join(tmp, "settings"), module.SETTINGS_FOLDER)
        self.assertEqual(os.path.join(tmp, "photos"), module.PHOTO_FOLDER)
        self.assertEqual(os.path.join(tmp, "tiles"), module.TILES_FOLDER)
        self.assertEqual(os.path.join(tmp, "docker"), module.docker_bin)
        printed = "".join(str(c.args[0]) for c in module._printed.call_args_list)
        self.assertNotIn("No database dump", printed)
        self.assertNotIn("No Folder", printed)
        self.assertNotIn("No docker found", printed)
        self.assertEqual(
            os.path.join(tmp, "settings", "cycle_django", "backup_database"), module.DATABASE_BACKUP_FOLDER
        )

    def test_second_settings_folder_used_when_first_has_no_dump(self):
        second = os.path.join(self.tmp.name, "second_settings")
        os.makedirs(os.path.join(second, "cycle_django", "backup_database"))
        open(os.path.join(second, "cycle_django", "backup_database", "CycleRides_dump.json.gz"), "w").close()
        module = self.deploy(extra_substitutions={
            "SETTINGS_FOLDERS = [": f'SETTINGS_FOLDERS = ["{os.path.join(self.tmp.name, "no_dump")}", "{second}", ',
        })
        self.assertEqual(second, module.SETTINGS_FOLDER)


class TestRunWithPrint(unittest.TestCase):

    def test_prints_and_runs(self):
        source = read_deploy_source()
        start = source.index("def run_with_print(")
        end = source.index("\n\n\n", start)
        function_source = source[start:end]
        namespace = {}
        exec(compile("import subprocess\n" + function_source, DEPLOY_PATH, "exec"), namespace)
        run_with_print = namespace["run_with_print"]
        result = MagicMock()
        with patch("subprocess.run", return_value=result) as run, patch("builtins.print") as p:
            out = run_with_print(["echo", "hello"])
        run.assert_called_once_with(["echo", "hello"])
        self.assertIs(result, out)
        p.assert_called_once_with("echo hello")

import os
import signal
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from f_offbook.errors import InstanceLocked
from f_offbook.runner import InstanceLock

SRC = str(Path(__file__).parent.parent / "src")
HOLDER = (
    "import sys, time\n"
    "from pathlib import Path\n"
    "from f_offbook.runner import InstanceLock\n"
    "with InstanceLock(Path(sys.argv[1])):\n"
    "    print('ready', flush=True)\n"
    "    time.sleep(60)\n"
)
TRY = (
    "import sys\n"
    "from pathlib import Path\n"
    "from f_offbook.errors import InstanceLocked\n"
    "from f_offbook.runner import InstanceLock\n"
    "try:\n"
    "    with InstanceLock(Path(sys.argv[1])):\n"
    "        sys.exit(0)\n"
    "except InstanceLocked:\n"
    "    sys.exit(3)\n"
)


def spawn_holder(path: Path) -> subprocess.Popen[str]:
    env = {**os.environ, "PYTHONPATH": SRC}
    proc = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(path)],
        stdout=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert proc.stdout is not None and proc.stdout.readline().strip() == "ready"
    return proc


def try_in_other_process(path: Path) -> int:
    env = {**os.environ, "PYTHONPATH": SRC}
    return subprocess.run([sys.executable, "-c", TRY, str(path)], env=env, check=False).returncode


def test_lock_file_is_private_and_records_the_pid(tmp_path: Path) -> None:
    path = tmp_path / "x.lock"
    with InstanceLock(path):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert path.read_text().strip() == str(os.getpid())


def test_second_acquire_in_the_same_process_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "x.lock"
    with InstanceLock(path), pytest.raises(InstanceLocked), InstanceLock(path):
        pass


def test_released_after_normal_exit_and_after_an_exception(tmp_path: Path) -> None:
    path = tmp_path / "x.lock"
    with InstanceLock(path):
        pass
    with pytest.raises(RuntimeError), InstanceLock(path):
        raise RuntimeError("boom")
    with InstanceLock(path):
        pass


def test_refused_in_another_process_while_held(tmp_path: Path) -> None:
    path = tmp_path / "x.lock"
    with InstanceLock(path):
        assert try_in_other_process(path) == 3
    assert try_in_other_process(path) == 0


def test_a_held_lock_blocks_a_second_process_and_dies_with_its_holder(tmp_path: Path) -> None:
    path = tmp_path / "x.lock"
    holder = spawn_holder(path)
    try:
        assert try_in_other_process(path) == 3
        with pytest.raises(InstanceLocked), InstanceLock(path):
            pass
    finally:
        holder.send_signal(signal.SIGKILL)
        holder.wait(timeout=10)
    with InstanceLock(path):
        pass

#!/usr/bin/env python3
import sys
import os
import subprocess
import time

# NOTE: Do NOT import anything here that needs be built (e.g. params)
from openpilot.common.basedir import BASEDIR
from openpilot.common.spinner import Spinner
from openpilot.common.text_window import TextWindow
from openpilot.common.hardware import HARDWARE, AGNOS

LFS_POINTER = b"version https://git-lfs.github.com/spec/v1\n"


def lfs_pointers() -> list[str]:
  """LFS tracked files that are still pointers. A checkout by stock git-lfs leaves them all as pointers, since .lfsconfig
  turns its downloads off: e.g. updating with the updater of a release from before the bucket LFS client."""
  out = subprocess.run(["git", "ls-files", "-z", ":(attr:filter=lfs)"], cwd=BASEDIR, capture_output=True, check=False).stdout
  pointers = []
  for name in filter(None, out.decode(errors="surrogateescape").split("\0")):
    path = os.path.join(BASEDIR, name)
    try:
      if os.path.getsize(path) < 1024:
        with open(path, "rb") as f:
          if f.read(len(LFS_POINTER)) == LFS_POINTER:
            pointers.append(name)
    except OSError:
      pass
  return pointers


def pull_lfs(spinner: Spinner) -> None:
  pointers = lfs_pointers()
  lfs = os.path.join(BASEDIR, "tools/lfs.sh")
  if not pointers or not os.path.isfile(lfs):
    return
  print(f"{len(pointers)} LFS files are pointers ({pointers[0]}, ...), pulling them")
  spinner.update("downloading models")
  # only the LFS files: the big model ONNX for a remote host is ~750MB and not needed to build or drive, and this runs at
  # boot on any network. The updater fetches it, unless the network is metered
  env = {**os.environ, "OPENPILOT_BIG_ONNX": "0"}
  for _ in range(3):
    if subprocess.run([lfs, "pull"], cwd=BASEDIR, env=env, check=False).returncode == 0 and not lfs_pointers():
      return
    time.sleep(5)


def build() -> None:
  spinner = Spinner()
  pull_lfs(spinner)
  spinner.update_progress(0, 100)

  HARDWARE.set_power_save(False)
  if AGNOS:
    os.sched_setaffinity(0, range(8))  # ensure we can use the isolcpus cores

  # building with all cores can result in using too much memory, so retry serially
  compile_output: list[bytes] = []
  for parallelism in ([], ["-j4"], ["-j1"]):
    compile_output.clear()
    with subprocess.Popen(["scons", *parallelism], cwd=BASEDIR, env={**os.environ, "PWD": BASEDIR}, stderr=subprocess.PIPE) as scons:
      assert scons.stderr is not None

      # Read progress from stderr and update spinner
      while scons.poll() is None:
        try:
          line = scons.stderr.readline()
          if line is None:
            continue
          line = line.rstrip()

          prefix = b'progress: '
          if line.startswith(prefix):
            progress = float(line[len(prefix):])
            spinner.update_progress(100 * min(1., progress / 100.), 100.)
          elif len(line):
            compile_output.append(line)
            print(line.decode('utf8', 'replace'))
        except Exception:
          pass

      # Drain and close the pipe before retrying or returning.
      for line in scons.stderr.read().split(b'\n'):
        line = line.rstrip()
        if len(line):
          compile_output.append(line)

    if scons.returncode == 0:
      break

  os.sync()

  if scons.returncode != 0:
    # Build failed log errors
    error_s = b"\n".join(compile_output).decode('utf8', 'replace')

    # Show TextWindow
    spinner.close()
    if not os.getenv("CI"):
      with TextWindow("openpilot failed to build\n \n" + error_s) as t:
        t.wait_for_exit()
    sys.exit(1)

if __name__ == "__main__":
  build()

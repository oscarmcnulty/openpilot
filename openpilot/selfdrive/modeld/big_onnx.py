#!/usr/bin/env python3
"""The big driving model's ONNX, for a remote model host (remote_model_server).

The device drives the big model from the precompiled big_driving_tinygrad.pkl. A remote host compiles the
model itself from the ONNX that pkl was built from, which comma publishes on Hugging Face. models/big_driving_onnx_pin.json
pins it: repo, revision and path on Hugging Face, plus the sha256 and size.

`tools/lfs.sh pull` (the installer, the updater and `op setup` all run it) calls `big_onnx.py fetch`, which downloads
the pinned ONNX into a cache outside the checkout: the updater cleans the checkout before every pull. The host gets
it from the device over USB (see remote_model.py) when it doesn't have it.

Stdlib only: tools/lfs.sh runs this by path, before openpilot is built.
"""
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

PIN_PATH = Path(__file__).resolve().parent / 'models' / 'big_driving_onnx_pin.json'
HF_URL = "https://huggingface.co"
READ_CHUNK = 1 << 20
HOST_MODELS_KEPT = 2  # a remote model host keeps the previous ONNX too, to fall back to; a device needs only its pin
SHA256_RE = re.compile(r'[0-9a-f]{64}')


def valid_sha256(sha256) -> bool:
  """sha256 names files in the cache, so it must be a hash and nothing else."""
  return isinstance(sha256, str) and SHA256_RE.fullmatch(sha256) is not None


def models_kept() -> int:
  return 1 if os.path.isfile('/AGNOS') else HOST_MODELS_KEPT


def load_pin(path: Path = PIN_PATH) -> dict | None:
  try:
    pin = json.loads(path.read_text())
    if not valid_sha256(pin['sha256']):
      return None
    return {'repo': pin['repo'], 'revision': pin['revision'], 'path': pin['path'], 'sha256': pin['sha256'], 'size': int(pin['size'])}
  except (OSError, ValueError, KeyError):
    return None


def cache_dir() -> Path:
  if 'OPENPILOT_BIG_ONNX_CACHE' in os.environ:
    return Path(os.environ['OPENPILOT_BIG_ONNX_CACHE'])
  if os.path.isfile('/AGNOS'):
    return Path('/data/models/big_driving_supercombo')  # survives reinstalls, which replace /data/openpilot
  return Path.home() / '.cache' / 'openpilot' / 'big_driving_supercombo'


def cached_path(sha256: str) -> Path:
  return cache_dir() / f'{sha256}.onnx'


def partial_path(sha256: str) -> Path:
  return cache_dir() / f'{sha256}.onnx.part'


def find_cached(sha256: str, size: int) -> Path | None:
  """The cached ONNX, if it's there. Only complete, verified files get their final name, the size is a cheap sanity check."""
  path = cached_path(sha256)
  try:
    return path if path.stat().st_size == size else None
  except OSError:
    return None


def sha256_file(path: Path) -> str:
  digest = hashlib.sha256()
  with path.open('rb') as f:
    while chunk := f.read(READ_CHUNK):
      digest.update(chunk)
  return digest.hexdigest()


def commit_partial(sha256: str, size: int) -> Path:
  """Verifies a complete .part file and gives it its final name. A bad file is removed."""
  part = partial_path(sha256)
  if part.stat().st_size != size or sha256_file(part) != sha256:
    part.unlink(missing_ok=True)
    raise ValueError(f"downloaded big model onnx does not match sha256 {sha256}")
  path = cached_path(sha256)
  os.replace(part, path)
  return path


def prune(keep: int) -> None:
  """Keeps the `keep` most recently used ONNXs: each one is ~750MB."""
  try:
    models = sorted(cache_dir().glob('*.onnx'), key=lambda p: p.stat().st_mtime, reverse=True)
  except OSError:
    return
  for path in models[keep:]:
    path.unlink(missing_ok=True)


def download(pin: dict, progress: bool = True) -> Path:
  """Downloads the pinned ONNX from Hugging Face, resuming a partial download."""
  if (path := find_cached(pin['sha256'], pin['size'])) is not None:
    return path
  cache_dir().mkdir(parents=True, exist_ok=True)
  part = partial_path(pin['sha256'])
  url = f"{HF_URL}/{pin['repo']}/resolve/{pin['revision']}/{pin['path']}"
  offset = part.stat().st_size if part.exists() else 0
  if offset > pin['size']:
    part.unlink()
    offset = 0
  if offset < pin['size']:
    headers = {'User-Agent': 'openpilot'}
    if offset:
      headers['Range'] = f'bytes={offset}-'
    if os.environ.get('HF_TOKEN'):
      headers['Authorization'] = f"Bearer {os.environ['HF_TOKEN']}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as response:
      if offset and response.status != 206:  # the server ignored the range, start over
        offset = 0
      with part.open('r+b' if offset else 'wb') as f:
        f.seek(offset)
        f.truncate()
        last = 0.
        while chunk := response.read(READ_CHUNK):
          f.write(chunk)
          offset += len(chunk)
          if progress and time.monotonic() - last > 5:
            last = time.monotonic()
            print(f"big_onnx: {offset / 1e6:.0f} / {pin['size'] / 1e6:.0f} MB", flush=True)
  return commit_partial(pin['sha256'], pin['size'])


def fetch() -> int:
  if os.environ.get('CI') or os.environ.get('OPENPILOT_BIG_ONNX', '1').upper() in ('0', 'OFF', 'NO', 'FALSE'):
    return 0
  pin = load_pin()
  if pin is None:
    return 0
  if find_cached(pin['sha256'], pin['size']) is None:
    print(f"big_onnx: downloading {pin['path']} ({pin['size'] / 1e6:.0f} MB) from {pin['repo']} to {cache_dir()}", flush=True)
  for attempt in range(3):
    try:
      path = download(pin)
      os.utime(path)
      prune(keep=models_kept())
      return 0
    except (OSError, ValueError, urllib.error.URLError) as e:
      print(f"big_onnx: download failed ({e}), attempt {attempt + 1}/3", file=sys.stderr, flush=True)
      time.sleep(5)
  return 1


def main() -> int:
  cmd = sys.argv[1] if len(sys.argv) > 1 else 'fetch'
  if cmd == 'fetch':
    return fetch()
  if cmd == 'path':
    pin = load_pin()
    path = find_cached(pin['sha256'], pin['size']) if pin is not None else None
    print(path or '')
    return 0 if path is not None else 1
  print(f"usage: {sys.argv[0]} [fetch|path]", file=sys.stderr)
  return 2


if __name__ == "__main__":
  sys.exit(main())

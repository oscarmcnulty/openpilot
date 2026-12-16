import hashlib
import http.server
import io
import os
import pickle
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, cast
from unittest import mock

from openpilot.selfdrive.modeld import big_onnx
from openpilot.selfdrive.modeld.helpers import modeld_pkl_path


class Server(http.server.ThreadingHTTPServer):
  def __init__(self, files: dict[str, bytes], honor_range: bool):
    self.files, self.honor_range, self.requests_seen = files, honor_range, []
    super().__init__(('127.0.0.1', 0), Handler)


class Handler(http.server.BaseHTTPRequestHandler):
  def do_GET(self):
    server = cast(Server, self.server)
    server.requests_seen.append((self.path, self.headers.get('Range')))
    data = server.files.get(self.path)
    if data is None:
      self.send_error(404)
      return
    start = 0
    rng = self.headers.get('Range')
    if rng and server.honor_range:
      start = int(rng.removeprefix('bytes=').split('-')[0])
      self.send_response(206)
    else:
      self.send_response(200)
    self.send_header('Content-Length', str(len(data) - start))
    self.end_headers()
    self.wfile.write(data[start:])

  def log_message(self, format: str, *args: object) -> None:  # noqa: A002  # stdlib override
    pass


class TestBigOnnx(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.env = mock.patch.dict(os.environ, {'OPENPILOT_BIG_ONNX_CACHE': self.tmp.name})
    self.env.start()
    self.data = os.urandom(3 * big_onnx.READ_CHUNK + 123)
    self.pin: dict[str, Any] = {'repo': 'org/models', 'revision': 'abc', 'path': 'run/1/big_driving_supercombo.onnx',
                'sha256': hashlib.sha256(self.data).hexdigest(), 'size': len(self.data)}

  def tearDown(self):
    self.env.stop()
    self.tmp.cleanup()

  def serve(self, honor_range=True):
    server = Server({'/org/models/resolve/abc/run/1/big_driving_supercombo.onnx': self.data}, honor_range)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    self.addCleanup(server.shutdown)
    patcher = mock.patch.object(big_onnx, 'HF_URL', f'http://127.0.0.1:{server.server_address[1]}')
    patcher.start()
    self.addCleanup(patcher.stop)
    return server

  def test_download_verifies_and_caches(self):
    server = self.serve()
    path = big_onnx.download(self.pin, progress=False)
    self.assertEqual(path, big_onnx.cached_path(self.pin['sha256']))
    self.assertEqual(path.read_bytes(), self.data)
    self.assertFalse(big_onnx.partial_path(self.pin['sha256']).exists())
    # cached: no second request
    big_onnx.download(self.pin, progress=False)
    self.assertEqual(len(server.requests_seen), 1)

  def test_download_resumes(self):
    for honor_range in (True, False):
      with self.subTest(honor_range=honor_range):
        big_onnx.cached_path(self.pin['sha256']).unlink(missing_ok=True)
        server = self.serve(honor_range)
        part = big_onnx.partial_path(self.pin['sha256'])
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(self.data[:1000])
        self.assertEqual(big_onnx.download(self.pin, progress=False).read_bytes(), self.data)
        self.assertEqual(server.requests_seen[-1][1], 'bytes=1000-')

  def test_bad_download_is_removed(self):
    self.serve()
    with self.assertRaises(ValueError):
      big_onnx.download(self.pin | {'sha256': '0' * 64}, progress=False)
    self.assertEqual(list(Path(self.tmp.name).iterdir()), [])

  def test_prune_keeps_newest(self):
    for i in range(3):
      p = big_onnx.cached_path(f'{i}' * 64)
      p.write_bytes(b'x')
      os.utime(p, (i, i))
    big_onnx.prune(keep=2)
    self.assertEqual(sorted(p.stem[0] for p in Path(self.tmp.name).glob('*.onnx')), ['1', '2'])

  def test_host_keeps_previous_model(self):
    with mock.patch('os.path.isfile', return_value=False):
      self.assertEqual(big_onnx.models_kept(), big_onnx.HOST_MODELS_KEPT)
    with mock.patch('os.path.isfile', side_effect=lambda path: path == '/AGNOS'):
      self.assertEqual(big_onnx.models_kept(), 1)

  def test_valid_sha256(self):
    self.assertTrue(big_onnx.valid_sha256('0' * 64))
    for bad in ('0' * 63, 'A' * 64, '../' + '0' * 61, None, 0):
      self.assertFalse(big_onnx.valid_sha256(bad))

  def test_fetch_skipped_in_ci(self):
    with mock.patch.dict(os.environ, {'CI': '1'}), mock.patch.object(big_onnx, 'download') as download:
      self.assertEqual(big_onnx.fetch(), 0)
      download.assert_not_called()


class TestPin(unittest.TestCase):
  def test_pin_valid(self):
    pin = big_onnx.load_pin()
    self.assertIsNotNone(pin)
    assert pin is not None
    self.assertEqual(len(pin['sha256']), 64)
    self.assertTrue(pin['path'].endswith('/big_driving_supercombo.onnx'))

  def test_pin_matches_big_model_pkl(self):
    """The pinned onnx must be the checkpoint the device's precompiled big model was built from."""
    pkl = modeld_pkl_path(True)
    with pkl.open('rb') as f:
      head = f.read(8)
      if head.startswith(b'version '):
        raise unittest.SkipTest("big model pkl is an LFS pointer")
      opcodes = f.read(struct.unpack('<q', head)[0])

    class Unpickler(pickle.Unpickler):
      def persistent_load(self, pid):  # weights are out of band, only the metadata is needed
        return None
    checkpoint = Unpickler(io.BytesIO(opcodes)).load()['metadata']['metadata']['model_checkpoint']
    pin = big_onnx.load_pin()
    assert pin is not None
    run, step = checkpoint.split('/')[-2:]
    self.assertEqual(pin['path'], f'{run}/{step}/big_driving_supercombo.onnx', f"pkl checkpoint {checkpoint}")


if __name__ == "__main__":
  unittest.main()

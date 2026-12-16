"""Run the driving policy on a machine plugged into the aux USB-C port, e.g. a Mac with an Apple GPU.

modeld keeps the warp on the device GPU and ships the warped frames (new_img) plus the small float
inputs to the host, which owns the model's recurrent state and runs the model JIT, like the chestnut
USB GPU path. The device is a USB gadget (see system/hardware/tici/remote_model_gadget.py) with one bulk
IN and one bulk OUT endpoint; the host drives it with libusb (remote_model_server.py).

Messages: 4 byte magic, 1 byte kind, 4 byte little-endian payload length, then the payload in
transfers of at most CHUNK bytes. Both sides always know the exact size of the next transfer, which
bulk USB needs.
  HELLO  device -> host  JSON {version, model: {sha256, size}}, the big model ONNX the device pins (big_onnx.py);
                         also resets the recurrent state
  OK     host -> device  JSON {input_shapes, output_slices} (in reply to HELLO), float32 output (RUN) or JSON {offset} (UPLOAD).
                         input_shapes are the inputs the device sends, {name: [shape, dtype]} in payload order
  RUN    device -> host  each input's bytes, in input_shapes order
  ERR    host -> device  UTF-8 error message
  NEED   host -> device  JSON {offset}, in reply to HELLO: the host doesn't have the device's ONNX, send it from offset
  UPLOAD device -> host  8 byte little-endian offset, then the next piece of the ONNX

Getting the ONNX to the host: the device has it from the install (big_onnx.py fetch). modeld only learns that the
host needs it from a NEED reply, while it is loading the models for a drive. It drives that drive on the small model
and starts a low priority uploader process (`python -m openpilot.selfdrive.modeld.remote_model upload`) that sends
the ONNX in UPLOAD messages, also after the drive ends. The host verifies it, compiles it and serves it from the next
drive on. An interrupted upload resumes from the host's partial file.
"""
import fcntl
import json
import os
import queue
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
import numpy as np
import usb1

from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.modeld.big_onnx import HOST_MODELS_KEPT, load_pin, find_cached, partial_path, commit_partial, prune, valid_sha256
from openpilot.system.hardware.tici.remote_model_gadget import EP_IN_FILE, EP_OUT_FILE

PROTOCOL_VERSION = 4
SETUP_TIMEOUT = 60.0  # hello: the host may still be loading weights
RUN_TIMEOUT = 0.15    # per frame, model runs at 20Hz. a miss falls modeld back to the small model
CHUNK = 64 * 1024
UPLOAD_CHUNK = 1 << 20
UPLOAD_TIMEOUT = 10.0  # per UPLOAD message
UPLOAD_LOCK = Path('/tmp/remote_model_upload.lock')

MAGIC = b'OPRM'
HEADER = struct.Struct('<4sBI')
UPLOAD_OFFSET = struct.Struct('<Q')
MSG_HELLO, MSG_OK, MSG_RUN, MSG_ERR, MSG_NEED, MSG_UPLOAD = range(1, 7)


class RemoteModelError(RuntimeError):
  pass


class ModelUploadNeeded(RemoteModelError):
  """The host doesn't have the device's big model ONNX and wants it from offset."""
  def __init__(self, offset: int):
    super().__init__(f"remote host needs the big model onnx (from byte {offset})")
    self.offset = offset


def pinned_model() -> dict | None:
  """The big model ONNX this device pins, as sent in HELLO."""
  pin = load_pin()
  return {'sha256': pin['sha256'], 'size': pin['size']} if pin is not None else None


class LinkTimeout(Exception):
  """Nothing arrived on the link within the timeout. Only raised for the header, so no message was lost."""


def input_nbytes(input_shapes: dict[str, tuple[tuple[int, ...], np.dtype]]) -> int:
  return sum(int(np.prod(shape)) * dtype.itemsize for shape, dtype in input_shapes.values())


def slices_to_json(output_slices: dict[str, slice]) -> dict[str, list]:
  return {k: [v.start, v.stop] for k, v in output_slices.items()}


def slices_from_json(d: dict[str, list]) -> dict[str, slice]:
  return {k: slice(start, stop) for k, (start, stop) in d.items()}


class Link:
  """Message framing over a byte transport. Subclasses implement one transfer of an exact size each way."""
  def write(self, data: bytes) -> None:
    raise NotImplementedError

  def read(self, n: int, header: bool = False) -> bytes:
    raise NotImplementedError

  def close(self) -> None:
    raise NotImplementedError

  def send(self, kind: int, payload: bytes = b'') -> None:
    self.write(HEADER.pack(MAGIC, kind, len(payload)))
    for off in range(0, len(payload), CHUNK):
      self.write(payload[off:off + CHUNK])

  def recv(self) -> tuple[int, bytes]:
    magic, kind, length = HEADER.unpack(self.read(HEADER.size, header=True))
    if magic != MAGIC:
      raise ConnectionError(f"bad magic {magic!r}, link out of sync")
    return kind, b''.join(self.read(min(CHUNK, length - off)) for off in range(0, length, CHUNK))


class FdLink(Link):
  """Device side: FunctionFS endpoint files. Also works on pipes, which the tests use."""
  def __init__(self, read_fd: int, write_fd: int):
    self.read_fd, self.write_fd = read_fd, write_fd

  @classmethod
  def open_gadget(cls) -> "FdLink":
    # ep1 is IN (device writes), ep2 is OUT (device reads)
    return cls(os.open(EP_OUT_FILE, os.O_RDONLY), os.open(EP_IN_FILE, os.O_WRONLY))

  def write(self, data: bytes) -> None:
    view = memoryview(data)
    while view:
      view = view[os.write(self.write_fd, view):]

  def read(self, n: int, header: bool = False) -> bytes:
    buf = bytearray()
    while len(buf) < n:
      part = os.read(self.read_fd, n - len(buf))
      if not part:
        raise ConnectionError("link closed")
      buf += part
    return bytes(buf)

  def close(self) -> None:
    os.close(self.read_fd)
    os.close(self.write_fd)


LIBUSB_ERROR_TIMEOUT = -7


class UsbLink(Link):
  """Host side: libusb bulk transfers to the gadget. Every libusb failure becomes a ConnectionError so the
  serve loop drops the link and reopens the device: a write times out when the device stopped reading
  (modeld died mid-request), NoDevice/IO when it unplugged or rebooted."""
  def __init__(self, handle, ep_in: int, ep_out: int, timeout: float = 1.0):
    self.handle, self.ep_in, self.ep_out = handle, ep_in, ep_out
    self.timeout_ms = int(timeout * 1000)

  def write(self, data: bytes) -> None:
    view = memoryview(data)
    try:
      while view:
        view = view[self.handle.bulkWrite(self.ep_out, view, timeout=self.timeout_ms):]
    except usb1.USBError as e:
      raise ConnectionError(f"usb write failed: {e}") from e

  def read(self, n: int, header: bool = False) -> bytes:
    try:
      data = self.handle.bulkRead(self.ep_in, n, timeout=self.timeout_ms)
    except usb1.USBError as e:
      # usb1 builds its USBError subclasses at runtime, so match the libusb error code
      if e.value == LIBUSB_ERROR_TIMEOUT:
        if header:
          raise LinkTimeout() from None
        raise ConnectionError("timeout mid-message") from None
      raise ConnectionError(f"usb read failed: {e}") from e
    if len(data) != n:
      raise ConnectionError(f"short transfer {len(data)} of {n}")
    return bytes(data)

  def close(self) -> None:
    self.handle.close()


class RemotePolicyClient:
  """Device side. Endpoint I/O blocks with no timeout when the host stops servicing the link, so it runs
  on a thread and requests wait on a queue with a deadline. A timed-out client is dead: modeld falls
  back to the small model and a fresh client is made on the next start."""
  def __init__(self, link: Link | None = None, run_timeout: float = RUN_TIMEOUT, setup_timeout: float = SETUP_TIMEOUT,
               model: dict | None = None, upload_timeout: float = UPLOAD_TIMEOUT):
    self.link = link if link is not None else FdLink.open_gadget()
    self.run_timeout, self.setup_timeout, self.upload_timeout = run_timeout, setup_timeout, upload_timeout
    self.model = model  # {sha256, size} of the big model ONNX, sent in HELLO
    self.dead = False
    self.input_shapes: dict[str, tuple[tuple[int, ...], np.dtype]] = {}
    self._requests: queue.Queue = queue.Queue()
    self._replies: queue.Queue = queue.Queue()
    threading.Thread(target=self._io_loop, daemon=True).start()

  def _io_loop(self) -> None:
    while (req := self._requests.get()) is not None:
      try:
        self.link.send(*req)
        self._replies.put(self.link.recv())
      except Exception as e:
        self._replies.put(e)
        return

  def _exchange(self, kind: int, payload: bytes, timeout: float) -> tuple[int, bytes]:
    if self.dead:
      raise RemoteModelError("remote model link is dead")
    self._requests.put((kind, payload))
    try:
      reply = self._replies.get(timeout=timeout)
    except queue.Empty:
      self.dead = True
      raise RemoteModelError(f"remote model timed out after {timeout}s") from None
    if isinstance(reply, Exception):
      self.dead = True
      raise RemoteModelError(f"remote model link failed: {reply!r}") from reply
    return reply

  def _request(self, kind: int, payload: bytes, timeout: float) -> bytes:
    kind, payload = self._exchange(kind, payload, timeout)
    if kind != MSG_OK:
      raise RemoteModelError(payload.decode(errors='replace') if kind == MSG_ERR else f"unexpected reply {kind}")
    return payload

  def connect(self) -> dict:
    """Resets the host's recurrent state. Returns the model metadata: input_shapes, output_slices.
    Raises ModelUploadNeeded when the host doesn't have the big model ONNX yet."""
    hello = json.dumps({'version': PROTOCOL_VERSION, 'model': self.model}).encode()
    kind, payload = self._exchange(MSG_HELLO, hello, self.setup_timeout)
    if kind == MSG_NEED:
      raise ModelUploadNeeded(int(json.loads(payload)['offset']))
    if kind != MSG_OK:
      raise RemoteModelError(payload.decode(errors='replace') if kind == MSG_ERR else f"unexpected reply {kind}")
    md = json.loads(payload)
    cloudlog.warning("remote model connected")
    self.input_shapes = {k: (tuple(shape), np.dtype(dtype)) for k, (shape, dtype) in md['input_shapes'].items()}
    return {'input_shapes': self.input_shapes, 'output_slices': slices_from_json(md['output_slices'])}

  def run(self, inputs: dict[str, np.ndarray]) -> np.ndarray:
    payload = b''.join(np.ascontiguousarray(inputs[k], dtype=dtype).tobytes() for k, (_, dtype) in self.input_shapes.items())
    # copy: frombuffer is read-only and the parser works in place
    return np.frombuffer(self._request(MSG_RUN, payload, self.run_timeout), dtype=np.float32).copy()

  def upload(self, path: Path, offset: int) -> None:
    """Sends the big model ONNX at path to the host, from offset on (after a NEED reply to HELLO)."""
    size = path.stat().st_size
    last_logged = -1
    with path.open('rb') as f:
      while offset < size:
        f.seek(offset)
        payload = UPLOAD_OFFSET.pack(offset) + f.read(UPLOAD_CHUNK)
        offset = int(json.loads(self._request(MSG_UPLOAD, payload, self.upload_timeout))['offset'])
        if (pct := offset * 10 // size) != last_logged:
          last_logged = pct
          cloudlog.warning(f"remote model upload {offset * 100 // size}% ({offset}/{size} bytes)")

  def close(self) -> None:
    """Releases the link, e.g. for the uploader process. The client is dead after this."""
    self.dead = True
    self._requests.put(None)
    self.link.close()


def upload_in_progress() -> bool:
  try:
    with UPLOAD_LOCK.open('a') as f:
      fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return False
  except BlockingIOError:
    return True
  except OSError:
    return False


def start_upload() -> bool:
  """Starts the uploader in its own session, so it outlives modeld and finishes after the drive. False when the
  device doesn't have the ONNX to send."""
  pin = load_pin()
  if pin is None or find_cached(pin['sha256'], pin['size']) is None:
    cloudlog.error("remote host needs the big model onnx, which isn't on this device either: run tools/lfs.sh pull")
    return False
  subprocess.Popen([sys.executable, '-m', 'openpilot.selfdrive.modeld.remote_model', 'upload'], start_new_session=True,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
  return True


def upload_main() -> int:
  """Device side uploader: sends the pinned ONNX to the host over the gadget, while modeld isn't using it."""
  pin = load_pin()
  path = find_cached(pin['sha256'], pin['size']) if pin is not None else None
  if pin is None or path is None:
    cloudlog.error("remote model upload: big model onnx not on this device")
    return 1
  with UPLOAD_LOCK.open('a') as lock:
    # upload_in_progress() holds the lock for an instant, an uploader for as long as it runs
    for _ in range(20):
      try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
      except BlockingIOError:
        time.sleep(0.05)
    else:
      return 0  # another uploader is at it
    os.nice(10)
    client = RemotePolicyClient(model={'sha256': pin['sha256'], 'size': pin['size']})
    try:
      client.connect()
      cloudlog.warning("remote model upload: the host has the model already")
    except ModelUploadNeeded as e:
      cloudlog.warning(f"remote model upload starting at byte {e.offset}")
      client.upload(path, e.offset)
      cloudlog.warning("remote model upload done")
    except RemoteModelError:
      cloudlog.exception("remote model upload failed")
      return 1
    finally:
      client.close()
  return 0


class RemotePolicyServer:
  """Host side, serves one device link at a time.

  policy must provide:
    input_shapes: {name: (shape, np.dtype)}, the inputs the device sends, in payload order
    output_slices: {name: slice} into the output
    reset() -> None: clear the recurrent state
    run(inputs: dict[str, np.ndarray]) -> np.ndarray[float32]

  model_sha256 names the ONNX the policy was compiled from, None serves any device. Without a policy the server only
  takes uploads. When the device pins another ONNX the server sets `want` to its sha256, either right away when the
  ONNX is in the cache or once the device uploaded it, and serve() returns so the caller can compile it. The caller adds
  the models that don't compile to `failed`: a device that pins one of those gets the loaded model, if there is one.
  """
  def __init__(self, policy=None, model_sha256: str | None = None):
    self.want: str | None = None
    self.failed: set[str] = set()
    self.upload: dict | None = None  # {sha256, size} being received
    self.set_policy(policy, model_sha256)

  def set_policy(self, policy, model_sha256: str | None = None) -> None:
    self.policy, self.model_sha256, self.want = policy, model_sha256, None
    if policy is not None:
      self.hello_reply = json.dumps({'input_shapes': {k: [list(shape), dtype.name] for k, (shape, dtype) in policy.input_shapes.items()},
                                     'output_slices': slices_to_json(policy.output_slices)}).encode()
      self.payload_nbytes = input_nbytes(policy.input_shapes)

  def serve(self, link: Link) -> None:
    """Runs until the link breaks or the server wants another model. Idle timeouts just keep waiting for the device."""
    while True:
      try:
        try:
          kind, payload = link.recv()
        except LinkTimeout:
          continue
        try:
          reply = self._dispatch(kind, payload)
        except Exception as e:
          reply = (MSG_ERR, str(e).encode())
        link.send(*reply)
      except Exception as e:
        print(f"link closed: {e}", flush=True)
        return
      if self.want is not None:
        return

  def _dispatch(self, kind: int, payload: bytes) -> tuple[int, bytes]:
    if kind == MSG_HELLO:
      hello = json.loads(payload)
      if hello.get('version') != PROTOCOL_VERSION:
        raise RemoteModelError(f"protocol version {hello.get('version')} != {PROTOCOL_VERSION}")
      model = hello.get('model')
      if model is not None and not valid_sha256(model.get('sha256')):
        raise RemoteModelError("bad model sha256 in HELLO")
      if self.policy is not None and (model is None or self.model_sha256 is None or model['sha256'] in (self.model_sha256, *self.failed)):
        self.policy.reset()
        return MSG_OK, self.hello_reply
      if model is None:
        raise RemoteModelError("no model loaded and the device pins none")
      sha256, size = model['sha256'], int(model['size'])
      if sha256 in self.failed:
        raise RemoteModelError(f"big model {sha256[:12]} failed to compile on the host")
      if find_cached(sha256, size) is not None:
        self.want = sha256
        raise RemoteModelError(f"host is loading big model {sha256[:12]}, it serves from the next drive")
      self.upload = {'sha256': sha256, 'size': size}
      part = partial_path(sha256)
      offset = part.stat().st_size if part.exists() else 0
      if offset > size:
        part.unlink()
        offset = 0
      print(f"device pins big model {sha256[:12]} which isn't here, asking for it from byte {offset}", flush=True)
      return MSG_NEED, json.dumps({'offset': offset}).encode()
    if kind == MSG_UPLOAD:
      return MSG_OK, json.dumps({'offset': self._receive(payload)}).encode()
    if self.policy is None:
      raise RemoteModelError("no model loaded")
    if kind == MSG_RUN:
      if len(payload) != self.payload_nbytes:
        raise RemoteModelError(f"bad RUN payload {len(payload)} bytes, want {self.payload_nbytes}")
      inputs, offset = {}, 0
      for k, (shape, dtype) in self.policy.input_shapes.items():
        inputs[k] = np.frombuffer(payload, dtype=dtype, count=int(np.prod(shape)), offset=offset).reshape(shape)
        offset += inputs[k].nbytes
      return MSG_OK, np.ascontiguousarray(self.policy.run(inputs), dtype=np.float32).tobytes()
    raise RemoteModelError(f"unknown message kind {kind}")

  def _receive(self, payload: bytes) -> int:
    if self.upload is None:
      raise RemoteModelError("UPLOAD without a NEED")
    sha256, size = self.upload['sha256'], self.upload['size']
    offset = UPLOAD_OFFSET.unpack_from(payload)[0]
    data = memoryview(payload)[UPLOAD_OFFSET.size:]
    part = partial_path(sha256)
    part.parent.mkdir(parents=True, exist_ok=True)
    have = part.stat().st_size if part.exists() else 0
    if offset != have or offset + len(data) > size:
      raise RemoteModelError(f"UPLOAD at byte {offset}, expected {have} of {size}")
    with part.open('ab') as f:
      f.write(data)
    have += len(data)
    if have == size:
      self.upload = None
      try:
        commit_partial(sha256, size)
      except ValueError as e:
        raise RemoteModelError(str(e)) from None
      prune(keep=HOST_MODELS_KEPT)
      print(f"received big model {sha256[:12]}", flush=True)
      self.want = sha256
    return have


if __name__ == "__main__":
  if sys.argv[1:] == ['upload']:
    sys.exit(upload_main())
  print(f"usage: python -m {__spec__.name if __spec__ else 'remote_model'} upload", file=sys.stderr)
  sys.exit(2)

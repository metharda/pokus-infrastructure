"""The inference_control role and the inference control endpoint.

The endpoint runs here for real: mutual TLS 1.3 with certificates shaped like
the role's (P-256, the tailnet name as subject alternative name, server and
client authentication, critical CA:FALSE), a fake vLLM and GPU exporter on
127.0.0.1, a fake GPU arbiter socket and a fake verification command. The
endpoint listens on 127.0.0.2, standing in for the tailnet address.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import errno
import http.server
import inspect
import json
import math
import queue
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, cast

import pinka_inference_control as control
import pinka_inference_forwarder as forwarder
import pinka_vllm_verify as vllm_verify
import pytest
from pinka_lab import checks as lab_checks

import pinka
from ansible_testlib import GROUP_VARS, ROLES, ansible_vars, evaluate, load_yaml, render_template

ROLE = ROLES / "inference_control"
HOST = "127.0.0.2"
needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")


def scope(**extra: Any) -> dict[str, Any]:
    variables: dict[str, Any] = {"machine_name": "pinka-gpu", "node_role": "inference", **extra}
    return ansible_vars(
        GROUP_VARS, ROLE / "defaults" / "main.yml", ROLE / "vars" / "main.yml", **variables
    )


def test_expected_peer_by_node_role() -> None:
    inference = scope(inference_lab_node="pinka-lab", inference_remote_node="other")
    assert evaluate("inference_control_expected_peer", inference) == "pinka-lab"
    lab = scope(node_role="lab", inference_lab_node="other", inference_remote_node="pinka-gpu")
    assert evaluate("inference_control_expected_peer", lab) == "pinka-gpu"
    assert evaluate("inference_control_expected_peer", scope()) == ""


def test_the_private_key_is_root_only_on_a_lab_node() -> None:
    # The lab node's forwarder runs
    # as root; only an inference node's endpoint account reads the key.
    inference = scope(node_role="inference")
    assert evaluate("inference_control_key_group", inference) == "pinka-inference"
    assert evaluate("inference_control_key_mode", inference) == "0640"
    lab = scope(node_role="lab")
    assert evaluate("inference_control_key_group", lab) == "root"
    assert evaluate("inference_control_key_mode", lab) == "0600"
    tasks = load_yaml(ROLES / "inference_control" / "tasks" / "main.yml")
    key = next(t for t in tasks if t["name"] == "Create the node's private key")
    module = key["community.crypto.openssl_privatekey"]
    assert (module["owner"], module["group"], module["mode"]) == (
        "root",
        "{{ inference_control_key_group }}",
        "{{ inference_control_key_mode }}",
    )


def test_settings_fit_the_endpoint(tmp_path: Path) -> None:
    variables = scope(inference_control_tailnet={"stdout_lines": ["100.64.0.7"]})
    path = tmp_path / "control.json"
    path.write_text(json.dumps(evaluate("inference_control_settings", variables)))
    config = control.Config.load(path)
    assert config.listen == "100.64.0.7"
    assert (config.api_port, config.control_port, config.verify_wait) == (18704, 18710, 60)
    assert (
        config.cert.parent
        == config.key.parent
        == config.peer.parent
        == Path("/etc/pinka/inference")
    )
    assert config.gpu_metrics == "http://127.0.0.1:18726/metrics"
    assert config.models == Path("/srv/pinka/models")
    socket_unit = render_template(
        "gpu_arbiter",
        "pinka-gpu-arbiter.socket.j2",
        {"gpu_arbiter_peer": "x", "gpu_arbiter_socket": "/run/pinka/gpu.sock"},
    )
    assert f"ListenStream={config.gpu_socket}\n" in socket_unit
    # The endpoint waits longer than the arbiter waits for a deployment.
    assert config.activate_timeout > 1200
    verify_task = load_yaml(ROLES / "vllm" / "tasks" / "verify.yml")[1]
    assert verify_task["ansible.builtin.command"]["argv"][0] == config.verify[0]
    # Before the tailnet is up (check mode only) the address falls back to loopback.
    fallback = evaluate("inference_control_settings", scope(inference_control_tailnet={}))
    assert fallback["listen"] == "127.0.0.1"


def test_unit() -> None:
    unit = render_template("inference_control", "pinka-inference-control.service.j2", scope())
    assert unit.startswith("# Managed by pinka (ansible/roles/inference_control/templates/")
    lines = set(unit.splitlines())
    for expected in (
        "ExecStart=/usr/local/libexec/pinka/inference-control"
        " --config /etc/pinka/inference/control.json",
        "ConditionPathExists=/etc/pinka/inference/peer.crt",
        "User=pinka-inference",
        "CapabilityBoundingSet=",
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "MemoryDenyWriteExecute=yes",
        "StateDirectory=pinka/inference-control",
        "WantedBy=pinka-lab.target",
        "PartOf=pinka-lab.target",
    ):
        assert expected in lines, expected
    denied = next(line for line in lines if line.startswith("InaccessiblePaths="))
    assert "-/etc/pinka/secrets" in denied.split("=", 1)[1].split()


@pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="needs systemd-analyze")
def test_unit_passes_systemd_analyze(tmp_path: Path) -> None:
    system = tmp_path / "etc" / "systemd" / "system"
    system.mkdir(parents=True)
    shutil.copytree(
        "/usr/lib/systemd/system", tmp_path / "usr" / "lib" / "systemd" / "system", symlinks=True
    )
    (system / "pinka-lab.target").write_text("[Unit]\nDescription=stub\n")
    program = tmp_path / "usr/local/libexec/pinka/inference-control"
    program.parent.mkdir(parents=True)
    program.write_text("#!/bin/sh\n")
    program.chmod(0o755)
    name = "pinka-inference-control.service"
    (system / name).write_text(
        render_template("inference_control", "pinka-inference-control.service.j2", scope())
    )
    done = subprocess.run(
        [
            "systemd-analyze",
            f"--root={tmp_path}",
            "verify",
            "--man=no",
            f"etc/systemd/system/{name}",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stderr.strip() == "", done.stderr


# --- the endpoint -------------------------------------------------------------------------------


def make_identity(directory: Path, name: str) -> tuple[Path, Path]:
    """A key and self-signed certificate with the extensions the role requests."""
    config = directory / f"{name}.cnf"
    config.write_text(
        "[req]\ndistinguished_name = dn\nx509_extensions = ext\nprompt = no\n"
        f"[dn]\nCN = {name}\n"
        "[ext]\nbasicConstraints = critical,CA:FALSE\n"
        "extendedKeyUsage = serverAuth,clientAuth\n"
        f"subjectAltName = DNS:{name}\nsubjectKeyIdentifier = hash\n"
    )
    key, cert = directory / f"{name}.key", directory / f"{name}.crt"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-config",
            str(config),
        ],
        check=True,
        capture_output=True,
    )
    return cert, key


def free_port(host: str = "127.0.0.1") -> int:
    with socket.socket() as probe:
        probe.bind((host, 0))
        port: int = probe.getsockname()[1]
        return port


class FakeHttp(http.server.BaseHTTPRequestHandler):
    """vLLM's and the GPU exporter's endpoints."""

    routes: ClassVar[dict[str, bytes]] = {
        "/health": b"",
        "/v1/models": json.dumps({"data": [{"id": "model-a"}]}).encode(),
        "/metrics": b"vllm_up 1\n",
        "/gpu": b"gpu_up 1\n",
    }

    def do_GET(self) -> None:
        body = self.routes.get(self.path)
        self.send_response(404 if body is None else 200)
        self.send_header("Content-Length", str(len(body or b"")))
        self.end_headers()
        self.wfile.write(body or b"")

    def log_message(self, format: str, *args: Any) -> None:
        """Quiet."""


@dataclass
class Endpoint:
    config: control.Config
    lab: tuple[Path, Path]
    inference_cert: Path
    mallory: tuple[Path, Path]
    arbiter_requests: list[dict[str, Any]] = field(default_factory=list)

    def context(self, identity: tuple[Path, Path] | None) -> ssl.SSLContext:
        context = ssl.create_default_context(cafile=str(self.inference_cert))
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.verify_flags |= ssl.VERIFY_X509_STRICT
        if identity:
            context.load_cert_chain(*identity)
        return context

    def call(
        self,
        method: str,
        path: str,
        body: bytes = b"",
        *,
        port: int | None = None,
        identity: tuple[Path, Path] | None = None,
        anonymous: bool = False,
        raw: bytes | None = None,
    ) -> tuple[int, bytes]:
        """One request over mutual TLS; status 0 when the endpoint refuses the connection."""
        context = self.context(None if anonymous else identity or self.lab)
        request = (
            raw
            or (
                f"{method} {path} HTTP/1.1\r\nHost: pinka-gpu\r\nContent-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode()
            + body
        )
        data = b""
        try:
            with (
                socket.create_connection((HOST, port or self.config.control_port), 10) as plain,
                context.wrap_socket(plain, server_hostname="pinka-gpu") as conn,
            ):
                conn.sendall(request)
                while chunk := conn.recv(65536):
                    data += chunk
        except (ssl.SSLError, OSError):
            return 0, b""
        head, _, payload = data.partition(b"\r\n\r\n")
        return (int(head.split()[1]), payload) if head else (0, b"")

    def json(self, method: str, path: str, body: bytes = b"") -> tuple[int, Any]:
        status, payload = self.call(method, path, body)
        return status, json.loads(payload)


def serve_unix(path: Path, requests: list[dict[str, Any]]) -> socket.socket:
    """The GPU arbiter's socket: records each request, answers ok."""
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen()

    def loop() -> None:
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn:
                line = conn.makefile("rb").readline()
                requests.append(json.loads(line))
                conn.sendall(b'{"ok": true}\n')

    threading.Thread(target=loop, daemon=True).start()
    return server


@pytest.fixture
def endpoint(tmp_path: Path) -> Iterator[Endpoint]:
    inference = make_identity(tmp_path, "pinka-gpu")
    lab = make_identity(tmp_path, "pinka-lab")
    mallory_dir = tmp_path / "mallory"
    mallory_dir.mkdir()
    mallory = make_identity(mallory_dir, "pinka-lab")  # same name, other key
    peer = tmp_path / "peer.crt"
    shutil.copy(lab[0], peer)
    api_port = free_port()
    vllm = http.server.ThreadingHTTPServer(("127.0.0.1", api_port), FakeHttp)
    gpu = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeHttp)
    for server in (vllm, gpu):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    (tmp_path / "current.yml").write_text(
        "id: dep-a\nversion: 2\nmodel_id: model-a\nprofile: ada-12g\noverrides:\n  x: 1\n"
    )
    manifest = tmp_path / "models" / "org" / "model-a" / "0123abc" / "MANIFEST.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"id": "model-a", "files": [{"path": "w", "sha256": "0" * 64}]}))
    adapter = tmp_path / "models" / "adapters" / "a" / ("1" * 64) / "MANIFEST.json"
    adapter.parent.mkdir(parents=True)
    adapter.write_text(json.dumps({"id": "model-a", "kind": "adapter"}))
    (tmp_path / "fingerprint.json").write_text(
        json.dumps({"hash": "f" * 64, "computed_at": "2026-01-01T00:00:00Z", "fingerprint": {}})
    )
    verify = tmp_path / "verify.py"
    verify.write_text(
        "import json, sys\nargs = sys.argv[1:]\n"
        "with open(args[args.index('--out') + 1], 'w') as out:\n"
        "    json.dump({'ok': True, 'args': args}, out)\n"
    )
    config = control.Config(
        listen=HOST,
        api_port=api_port,
        control_port=free_port(HOST),
        cert=inference[0],
        key=inference[1],
        peer=peer,
        gpu_socket=tmp_path / "gpu.sock",
        gpu_metrics=f"http://127.0.0.1:{gpu.server_address[1]}/gpu",
        current=tmp_path / "current.yml",
        verify=(sys.executable, str(verify)),
        state_dir=tmp_path / "state",
        models=tmp_path / "models",
        fingerprint=tmp_path / "fingerprint.json",
    )
    result = Endpoint(config, lab, inference[0], mallory)
    helper = serve_unix(config.gpu_socket, result.arbiter_requests)
    loop = asyncio.new_event_loop()
    task = loop.create_task(control.serve(config))

    def run() -> None:
        with contextlib.suppress(asyncio.CancelledError):
            loop.run_until_complete(task)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    for _ in range(100):
        with (
            contextlib.suppress(OSError),
            socket.create_connection((HOST, config.control_port), 0.1),
        ):
            break
        threading.Event().wait(0.05)
    yield result
    loop.call_soon_threadsafe(task.cancel)
    thread.join(10)
    loop.close()
    helper.close()
    for server in (vllm, gpu):
        server.shutdown()
        server.server_close()


@needs_openssl
def test_control_api(endpoint: Endpoint) -> None:
    status, health = endpoint.json("GET", "/health")
    assert status == 200
    assert health == {
        "ok": True,
        "vllm_status": 200,
        "deployment": {"id": "dep-a", "version": "2", "model_id": "model-a", "profile": "ada-12g"},
        "fingerprint": {"hash": "f" * 64, "computed_at": "2026-01-01T00:00:00Z"},
    }
    status, model = endpoint.json("GET", "/model")
    assert status == 200
    assert model["models"] == {"data": [{"id": "model-a"}]}
    assert model["manifest"]["files"] == [{"path": "w", "sha256": "0" * 64}]  # not the adapter's
    status, metrics = endpoint.call("GET", "/metrics")
    assert (status, metrics) == (200, b"vllm_up 1\ngpu_up 1\n")
    status, report = endpoint.json("POST", "/verify")
    assert status == 200
    args = report["args"]
    assert args[args.index("--deployment") + 1] == "dep-a@2"
    assert args[args.index("--model") + 1] == "model-a"
    assert args[args.index("--port") + 1] == str(endpoint.config.api_port)
    assert args[args.index("--wait") + 1] == "60"


@needs_openssl
def test_activate_goes_through_the_gpu_arbiter(endpoint: Endpoint) -> None:
    for bad in (b'{"deployment": "../x@1"}', b'{"deployment": "dep-a"}', b"[]", b"not json"):
        assert endpoint.json("POST", "/activate", bad)[0] == 400, bad
    assert endpoint.arbiter_requests == []
    status, answer = endpoint.json("POST", "/activate", b'{"deployment": "dep-b@3"}')
    assert (status, answer) == (200, {"ok": True})
    assert endpoint.arbiter_requests == [{"request": "serve", "deployment": "dep-b@3"}]


@needs_openssl
def test_nothing_else_is_answered(endpoint: Endpoint) -> None:
    for method, path in (
        ("GET", "/"),
        ("POST", "/health"),
        ("GET", "/activate"),
        ("DELETE", "/model"),
    ):
        assert endpoint.json(method, path)[0] == 404, (method, path)
    assert endpoint.call("GET", "", raw=b"garbage\r\n\r\n")[0] == 400
    big = b"x" * (control.MAX_BODY + 1)
    assert endpoint.call("POST", "/activate", big)[0] == 400
    many = b"GET /health HTTP/1.1\r\n" + b"X-A: b\r\n" * (control.MAX_HEADER_LINES + 1) + b"\r\n"
    assert endpoint.call("GET", "", raw=many)[0] == 400


@needs_openssl
def test_api_port_forwards_to_vllm(endpoint: Endpoint) -> None:
    status, body = endpoint.call("GET", "/v1/models", port=endpoint.config.api_port)
    assert status == 200
    assert json.loads(body) == {"data": [{"id": "model-a"}]}


@needs_openssl
def test_only_the_paired_lab_node_gets_in(endpoint: Endpoint) -> None:
    for port in (endpoint.config.control_port, endpoint.config.api_port):
        assert endpoint.call("GET", "/health", port=port)[0] == 200
        # Another certificate with the lab node's name, or none at all, is refused.
        assert endpoint.call("GET", "/health", port=port, identity=endpoint.mallory) == (0, b"")
        assert endpoint.call("GET", "/health", port=port, anonymous=True) == (0, b"")


def test_not_paired(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "control.json"
    path.write_text(json.dumps({"listen": HOST, "peer": str(tmp_path / "peer.crt")}))
    assert control.main(["--config", str(path)]) == 1
    assert "not paired" in capsys.readouterr().err


def test_units_carry_what_doctor_checks() -> None:
    """The hardening doctor compares (pinka_unit_hardening) is in the unit template."""
    rendered = [render_template("inference_control", "pinka-inference-control.service.j2", scope())]
    for text in rendered:
        lines = set(text.splitlines())
        for key, value in pinka.UNIT_HARDENING.items():
            assert f"{key}={value}" in lines, (key, text.splitlines()[2])


# --- the inference forwarder of a lab node ---------------------------------------

FORWARDER_HOST = "127.0.0.3"
PEER_HOST = "127.0.0.4"


class FakeClock:
    """A monotonic clock the test moves; the forwarder's idle watchers sleep on it."""

    def __init__(self) -> None:
        self.now = 0.0
        self._lock = threading.Lock()
        self._sleepers: list[tuple[float, asyncio.AbstractEventLoop, asyncio.Future[None]]] = []

    def __call__(self) -> float:
        with self._lock:
            return self.now

    async def sleep(self, seconds: float) -> None:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()
        with self._lock:
            entry = (self.now + seconds, loop, future)
            self._sleepers.append(entry)
        try:
            await future
        finally:
            with self._lock, contextlib.suppress(ValueError):
                self._sleepers.remove(entry)

    def sleeping(self) -> int:
        with self._lock:
            return len(self._sleepers)

    def advance(self, seconds: float) -> None:
        """Move the clock; wake every sleeper whose time has come."""
        with self._lock:
            self.now += seconds
            due = [s for s in self._sleepers if s[0] <= self.now]
            self._sleepers = [s for s in self._sleepers if s[0] > self.now]
        for _, loop, future in due:
            loop.call_soon_threadsafe(_wake, future)


def _wake(future: asyncio.Future[None]) -> None:
    if not future.done():
        future.set_result(None)


def wait_until(condition: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def is_open(conn: socket.socket) -> bool:
    """Whether the connection is still open: nothing arrives, and it is not closed."""
    conn.settimeout(0.2)
    try:
        return conn.recv(1) != b""
    except TimeoutError:
        return True
    except OSError:
        return False


def is_closed(conn: socket.socket) -> bool:
    """Whether the connection is closed (EOF or reset) within a few seconds."""
    conn.settimeout(5)
    try:
        return conn.recv(1) == b""
    except TimeoutError:
        return False
    except OSError:
        return True


def connect(port: int) -> socket.socket:
    """Connect to the forwarder's port, once it listens (it starts its two ports in turn)."""
    deadline = time.monotonic() + 10
    while True:
        try:
            return socket.create_connection((FORWARDER_HOST, port), 10)
        except ConnectionRefusedError:
            assert time.monotonic() < deadline, f"nothing listens on {port}"
            time.sleep(0.01)


class ForwardEnds:
    """The connections the forwarder is done with, every task ended, and how each ended."""

    def __init__(self) -> None:
        self.ends: queue.Queue[tuple[int, str]] = queue.Queue()
        self.running: dict[int, tuple[asyncio.AbstractEventLoop, asyncio.Task[Any]]] = {}

    def wait(self, port: int, how: str = "returned") -> bool:
        """Whether a connection on ``port`` ends within 5 s, and as ``how`` says.

        The readiness probe's connection, on the other port, is skipped.
        """
        deadline = time.monotonic() + 5
        while (left := deadline - time.monotonic()) > 0:
            try:
                ended_port, ended_how = self.ends.get(timeout=left)
            except queue.Empty:
                break
            if ended_port == port:
                return ended_how == how
        return False

    def cancel(self, port: int) -> None:
        """Cancel the forwarder's task for the connection on ``port``."""
        loop, task = self.running[port]
        loop.call_soon_threadsafe(task.cancel)


@pytest.fixture
def forward_ends(monkeypatch: pytest.MonkeyPatch) -> ForwardEnds:
    """Records each connection the forwarder is done with."""
    ends = ForwardEnds()
    original = forwarder.forward

    async def counted(*args: Any, port: int, **kwargs: Any) -> None:
        task = asyncio.current_task()
        assert task is not None
        ends.running[port] = (asyncio.get_running_loop(), task)
        how = "raised"
        try:
            await original(*args, port=port, **kwargs)
            how = "returned"
        except asyncio.CancelledError:
            how = "cancelled"
            raise
        finally:
            ends.ends.put((port, how))

    monkeypatch.setattr(forwarder, "forward", counted)
    return ends


class FakePeer:
    """The paired inference node, reduced to a TLS server the test drives.

    It accepts the lab node's certificate only and hands each accepted
    connection to the test; with ``handshake=False`` it accepts TCP and
    never answers TLS, like a node that hangs.
    """

    def __init__(
        self, identity: tuple[Path, Path], client: Path, *, handshake: bool = True
    ) -> None:
        self.listener = socket.create_server((PEER_HOST, 0))
        self.port: int = self.listener.getsockname()[1]
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_3
        self.context.load_cert_chain(*identity)
        self.context.verify_mode = ssl.CERT_REQUIRED
        self.context.load_verify_locations(cafile=str(client))
        self.handshake = handshake
        self.accepted: queue.Queue[socket.socket] = queue.Queue()
        self.held: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            self.held.append(conn)
            if not self.handshake:
                continue
            try:
                tls = self.context.wrap_socket(conn, server_side=True)
            except (OSError, ssl.SSLError):
                continue
            self.held.append(tls)
            self.accepted.put(tls)

    def close(self) -> None:
        self.listener.close()
        for conn in self.held:
            conn.close()


@pytest.fixture
def lab_and_node(tmp_path: Path) -> tuple[tuple[Path, Path], tuple[Path, Path]]:
    return make_identity(tmp_path, "pinka-lab"), make_identity(tmp_path, "pinka-gpu")


def peer_config(
    lab: tuple[Path, Path], node: tuple[Path, Path], peer: FakePeer, *, control: bool = False
) -> forwarder.Config:
    """The forwarder's settings with the fake peer on the API port, or on the control port."""
    other = free_port(FORWARDER_HOST)
    return forwarder.Config(
        remote=PEER_HOST,
        listen=FORWARDER_HOST,
        api_port=other if control else peer.port,
        control_port=peer.port if control else other,
        cert=lab[0],
        key=lab[1],
        peer=node[0],
    )


@contextlib.contextmanager
def running_forwarder(
    config: forwarder.Config, clock: FakeClock | None = None, probe: int | None = None
) -> Iterator[None]:
    """Run the forwarder in a thread until the block ends.

    It is ready once ``probe`` (the control port unless given) takes a
    connection; that connection dials the node on the same port, so give a
    port the fake peer is not on.
    """
    loop = asyncio.new_event_loop()
    task = loop.create_task(
        forwarder.serve(config)
        if clock is None
        else forwarder.serve(config, clock=clock, sleep=clock.sleep)
    )

    def run() -> None:
        with contextlib.suppress(asyncio.CancelledError):
            loop.run_until_complete(task)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    for _ in range(100):
        with (
            contextlib.suppress(OSError),
            socket.create_connection((FORWARDER_HOST, probe or config.control_port), 0.1),
        ):
            break
        threading.Event().wait(0.05)
    try:
        yield
    finally:
        loop.call_soon_threadsafe(task.cancel)
        thread.join(10)
        loop.close()


def plain_http(port: int, method: str, path: str, body: bytes = b"") -> tuple[int, bytes]:
    """One plain HTTP request on the forwarder's loopback port; 0 if nothing answers."""
    request = (
        f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode() + body
    data = b""
    try:
        with socket.create_connection((FORWARDER_HOST, port), 10) as conn:
            conn.sendall(request)
            while chunk := conn.recv(65536):
                data += chunk
    except OSError:
        return 0, b""
    if not data:
        return 0, b""
    head, _, payload = data.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), payload


def forwarder_config(
    endpoint: Endpoint, tmp_path: Path, peer: Path | None = None
) -> forwarder.Config:
    trusted = tmp_path / "forwarder-peer.crt"
    shutil.copy(peer or endpoint.inference_cert, trusted)
    return forwarder.Config(
        remote=HOST,
        listen=FORWARDER_HOST,
        api_port=endpoint.config.api_port,
        control_port=endpoint.config.control_port,
        cert=endpoint.lab[0],
        key=endpoint.lab[1],
        peer=trusted,
    )


@needs_openssl
def test_the_forwarder_passes_both_apis_through(endpoint: Endpoint, tmp_path: Path) -> None:
    # Platform services speak plain HTTP on the loopback; the forwarder adds
    # this node's client certificate and accepts only the paired node.
    with running_forwarder(forwarder_config(endpoint, tmp_path)):
        status, body = plain_http(endpoint.config.api_port, "GET", "/v1/models")
        assert (status, json.loads(body)) == (200, {"data": [{"id": "model-a"}]})
        status, body = plain_http(endpoint.config.control_port, "GET", "/health")
        assert status == 200 and json.loads(body)["ok"] is True
        status, body = plain_http(
            endpoint.config.control_port, "POST", "/activate", b'{"deployment": "dep-c@1"}'
        )
        assert (status, json.loads(body)) == (200, {"ok": True})
        assert endpoint.arbiter_requests == [{"request": "serve", "deployment": "dep-c@1"}]
        # The endpoint's own rules still hold behind the forwarder.
        assert plain_http(endpoint.config.control_port, "POST", "/train")[0] == 404


@needs_openssl
def test_the_forwarder_trusts_only_the_paired_node(endpoint: Endpoint, tmp_path: Path) -> None:
    # Paired with another certificate: the real node's is refused, nothing passes.
    config = forwarder_config(endpoint, tmp_path, peer=endpoint.mallory[0])
    with running_forwarder(config):
        for port in (endpoint.config.api_port, endpoint.config.control_port):
            assert plain_http(port, "GET", "/health") == (0, b"")
    assert endpoint.arbiter_requests == []


def test_forwarder_settings_fit_the_program(tmp_path: Path) -> None:
    variables = scope(node_role="lab", inference_remote_node="pinka-gpu")
    settings = evaluate("inference_control_forwarder_settings", variables)
    path = tmp_path / "forwarder.json"
    path.write_text(json.dumps(settings))
    config = forwarder.Config.load(path)
    assert (config.remote, config.listen) == ("pinka-gpu", "127.0.0.1")
    assert (config.api_port, config.control_port) == (18704, 18710)
    assert config.key == Path("/etc/pinka/inference/self.key")
    unit = render_template("inference_control", "pinka-inference-forwarder.service.j2", variables)
    assert "ExecStart=/usr/local/libexec/pinka/inference-forwarder --config " in unit
    assert "\nUser=" not in unit  # root: it alone reads the client key
    assert "IPAddressDeny=any" in unit
    assert evaluate("inference_control_forwarder_config", variables).endswith("forwarder.json")
    # Doctor's inference.remote waits longer than the forwarder's connect
    # timeout and the endpoint's own wait for vLLM together, so a node that
    # cannot be reached shows as the forwarder's closed connection.
    fetch_timeout = inspect.signature(control._fetch).parameters["timeout"].default
    assert forwarder.CONNECT_TIMEOUT + fetch_timeout < lab_checks.REMOTE_HEALTH_TIMEOUT
    # The idle timeouts: 300 s on the API port; on the control port longer than
    # the endpoint's longest requests, from the same variables as the endpoint's.
    assert (config.idle_timeout, config.control_idle_timeout) == (300, 1560)
    endpoint_settings = tmp_path / "control.json"
    endpoint_settings.write_text(json.dumps(evaluate("inference_control_settings", scope())))
    endpoint = control.Config.load(endpoint_settings)
    request_timeout = inspect.signature(vllm_verify.http).parameters["timeout"].default
    assert request_timeout == 120  # the vars' 4 * 120
    calls = [
        node
        for node in ast.walk(ast.parse(inspect.getsource(vllm_verify)))
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "http"
    ]
    assert calls, "vllm-verify no longer calls http"
    assert all(len(c.args) < 5 and not c.keywords for c in calls), "a call sets its own timeout"
    verify = endpoint.verify_wait + 4 * request_timeout  # its wait, then four requests
    assert config.control_idle_timeout > max(endpoint.activate_timeout, verify)
    slower = scope(
        node_role="lab", inference_remote_node="pinka-gpu", gpu_arbiter_serve_timeout=3600
    )
    assert evaluate("inference_control_forwarder_settings", slower)["control_idle_timeout"] == 3960
    longer_verify = scope(
        node_role="lab", inference_remote_node="pinka-gpu", inference_control_verify_wait=2000
    )
    settings = evaluate("inference_control_forwarder_settings", longer_verify)
    assert settings["control_idle_timeout"] == 2000 + 4 * 120 + 60


@needs_openssl
def test_the_forwarder_closes_a_connection_idle_for_its_idle_timeout(
    lab_and_node: tuple[tuple[Path, Path], tuple[Path, Path]],
) -> None:
    # A lost inference node never makes a platform request hang on an
    # established connection: once nothing has passed either way for 300 s,
    # the forwarder closes both sides. Data in either direction starts it again.
    # A sleeper still registered right after an advance was not woken.
    lab, node = lab_and_node
    peer = FakePeer(node, lab[0])
    clock = FakeClock()
    config = peer_config(lab, node, peer)
    assert config.idle_timeout == 300.0
    try:
        with (
            running_forwarder(config, clock),
            connect(peer.port) as conn,
        ):
            upstream = peer.accepted.get(timeout=10)
            wait_until(lambda: clock.sleeping() == 1)  # passed through; nothing moves
            clock.advance(299)
            assert clock.sleeping() == 1
            assert is_open(conn)
            # The lab node's side sends: the node receives it, the timeout starts again.
            conn.sendall(b"a")
            upstream.settimeout(10)
            assert upstream.recv(1) == b"a"
            clock.advance(1)  # 300 s since the connection, 1 s since the data
            wait_until(lambda: clock.sleeping() == 1)
            assert is_open(conn)
            # The node's side sends: the lab node's side receives it, and the same.
            clock.advance(100)
            assert clock.sleeping() == 1
            upstream.sendall(b"b")
            conn.settimeout(10)
            assert conn.recv(1) == b"b"
            clock.advance(199)  # 300 s since the first data, 199 s since the second
            wait_until(lambda: clock.sleeping() == 1)
            assert is_open(conn)
            clock.advance(100)  # 299 s since anything passed
            assert clock.sleeping() == 1
            assert is_open(conn)
            clock.advance(1)  # 300 s since anything passed
            assert is_closed(conn)
            assert is_closed(upstream)
    finally:
        peer.close()


@needs_openssl
def test_the_idle_timeout_counts_from_the_last_data_to_the_fraction(
    lab_and_node: tuple[tuple[Path, Path], tuple[Path, Path]],
) -> None:
    # Data that passed half a second after the connection keeps it open until
    # 300 s after that data, not 300 s after the connection: the watcher, woken
    # at 300 s, waits the half second still left.
    lab, node = lab_and_node
    peer = FakePeer(node, lab[0])
    clock = FakeClock()
    config = peer_config(lab, node, peer)
    try:
        with (
            running_forwarder(config, clock),
            connect(peer.port) as conn,
        ):
            upstream = peer.accepted.get(timeout=10)
            wait_until(lambda: clock.sleeping() == 1)
            clock.advance(0.5)
            conn.sendall(b"a")
            upstream.settimeout(10)
            assert upstream.recv(1) == b"a"
            clock.advance(299.5)  # 300 s since the connection, 299.5 s since the data
            wait_until(lambda: clock.sleeping() == 1)
            assert is_open(conn)
            clock.advance(0.5)  # 300 s since the data
            assert is_closed(conn)
            assert is_closed(upstream)
    finally:
        peer.close()


@needs_openssl
def test_the_control_port_outlasts_its_longest_request(
    lab_and_node: tuple[tuple[Path, Path], tuple[Path, Path]],
) -> None:
    # POST /activate sends nothing until the arbiter answers (up to 1500 s by
    # default): the control port's idle timeout is longer, so an activation
    # under way is never cut, and a lost node is still noticed after it.
    lab, node = lab_and_node
    peer = FakePeer(node, lab[0])
    clock = FakeClock()
    config = peer_config(lab, node, peer, control=True)
    assert config.control_idle_timeout == 1560.0
    try:
        with (
            running_forwarder(config, clock, probe=config.api_port),
            connect(peer.port) as conn,
        ):
            peer.accepted.get(timeout=10)
            wait_until(lambda: clock.sleeping() == 1)
            clock.advance(1559)
            assert clock.sleeping() == 1
            assert is_open(conn)
            clock.advance(1)
            assert is_closed(conn)
    finally:
        peer.close()


@needs_openssl
def test_a_connection_stuck_on_a_node_that_reads_nothing_is_closed(
    lab_and_node: tuple[tuple[Path, Path], tuple[Path, Path]],
    forward_ends: ForwardEnds,
) -> None:
    # The node takes no more data (gone, its buffers full): the forwarder's
    # write waits, nothing passes, and the idle timeout still ends it, on both
    # sides: the forwarder is done with the connection while the node still
    # reads nothing.
    lab, node = lab_and_node
    peer = FakePeer(node, lab[0])
    clock = FakeClock()
    try:
        with (
            running_forwarder(peer_config(lab, node, peer), clock),
            connect(peer.port) as conn,
        ):
            peer.accepted.get(timeout=10)
            wait_until(lambda: clock.sleeping() == 1)
            # Send until nothing more is taken for half a second: every buffer
            # on the way is full, and the forwarder waits on its write for good.
            conn.setblocking(False)
            sent, refused_since = 0, None
            while refused_since is None or time.monotonic() - refused_since < 0.5:
                try:
                    sent += conn.send(b"x" * 65536)
                    refused_since = None
                except BlockingIOError:
                    refused_since = refused_since or time.monotonic()
                    time.sleep(0.01)
                assert sent < 256 * 1024 * 1024, "the forwarder never stopped taking data"
            clock.advance(299)
            assert clock.sleeping() == 1
            clock.advance(1)
            assert is_closed(conn)
            assert forward_ends.wait(peer.port)
    finally:
        peer.close()


@needs_openssl
def test_a_client_that_reads_nothing_is_closed_too(
    lab_and_node: tuple[tuple[Path, Path], tuple[Path, Path]],
    forward_ends: ForwardEnds,
) -> None:
    # The other way round: the node sends, the platform's client takes nothing
    # more, the forwarder's write to it waits, and the idle timeout still ends
    # the connection on both sides.
    lab, node = lab_and_node
    peer = FakePeer(node, lab[0])
    clock = FakeClock()
    try:
        with running_forwarder(peer_config(lab, node, peer), clock), connect(peer.port):
            upstream = peer.accepted.get(timeout=10)
            wait_until(lambda: clock.sleeping() == 1)
            upstream.setblocking(False)
            sent, refused_since = 0, None
            while refused_since is None or time.monotonic() - refused_since < 0.5:
                try:
                    sent += upstream.send(b"x" * 16384)
                    refused_since = None
                except (BlockingIOError, ssl.SSLWantWriteError):
                    refused_since = refused_since or time.monotonic()
                    time.sleep(0.01)
                assert sent < 256 * 1024 * 1024, "the forwarder never stopped taking data"
            clock.advance(299)
            assert clock.sleeping() == 1
            clock.advance(1)
            assert forward_ends.wait(peer.port)
    finally:
        peer.close()


@needs_openssl
def test_a_cancelled_connection_ends_on_both_sides(
    lab_and_node: tuple[tuple[Path, Path], tuple[Path, Path]],
    forward_ends: ForwardEnds,
) -> None:
    # The forwarder's task for a connection is cancelled: both sides are
    # closed, its watcher ends, and the cancellation is not swallowed.
    lab, node = lab_and_node
    peer = FakePeer(node, lab[0])
    clock = FakeClock()
    try:
        with running_forwarder(peer_config(lab, node, peer), clock), connect(peer.port) as conn:
            upstream = peer.accepted.get(timeout=10)
            wait_until(lambda: clock.sleeping() == 1)
            forward_ends.cancel(peer.port)
            assert forward_ends.wait(peer.port, "cancelled")
            assert clock.sleeping() == 0
            assert is_closed(conn)
            assert is_closed(upstream)
    finally:
        peer.close()


@needs_openssl
def test_a_connection_closed_by_both_ends_leaves_nothing_behind(
    lab_and_node: tuple[tuple[Path, Path], tuple[Path, Path]],
    forward_ends: ForwardEnds,
) -> None:
    # A request that ends normally: the forwarder is done with the connection,
    # and its idle watcher ends with it instead of waiting out the timeout.
    lab, node = lab_and_node
    peer = FakePeer(node, lab[0])
    clock = FakeClock()
    try:
        with running_forwarder(peer_config(lab, node, peer), clock):
            with connect(peer.port):
                upstream = peer.accepted.get(timeout=10)
                wait_until(lambda: clock.sleeping() == 1)
            upstream.settimeout(10)
            assert upstream.recv(1) == b""  # the lab node's side is closed
            upstream.close()
            assert forward_ends.wait(peer.port)
            assert clock.sleeping() == 0
    finally:
        peer.close()


@pytest.mark.parametrize(
    "error",
    [OSError(errno.EHOSTUNREACH, "No route to host"), TimeoutError(errno.ETIMEDOUT, "timed out")],
)
def test_a_pump_ends_on_any_socket_error(error: OSError) -> None:
    # A lost node's errors are not all ConnectionErrors: each ends the pump,
    # which closes the other side.
    closed: list[bool] = []

    class Writer:
        def close(self) -> None:
            closed.append(True)

    async def pump() -> None:
        reader = asyncio.StreamReader()
        reader.set_exception(error)
        activity = forwarder.Activity(time.monotonic)
        await forwarder._pump(reader, cast("asyncio.StreamWriter", Writer()), activity)

    asyncio.run(pump())
    assert closed == [True]


class Side:
    """One side of a forwarded connection, its transport and writer as asyncio's behave.

    ``reader`` is a real ``asyncio.StreamReader`` reading from this
    transport, so it pauses and resumes it as on a host. An abort ends the
    connection on a later loop step, as asyncio does: the reader gets its
    end of file, then a write waiting to drain returns. With ``tls`` it behaves
    as CPython 3.12's TLS transport (``asyncio/sslproto.py``): closing it
    once it is closed or aborted drops its protocol, and resuming reading
    then raises ``AttributeError``. With ``full``, its peer reads nothing
    and every buffer on the way is full: a write waits to drain until the
    abort. Every use after the abort is
    recorded.
    """

    def __init__(self, name: str, events: list[str], *, tls: bool, full: bool = False) -> None:
        self.name, self.events, self.tls, self.full = name, events, tls, full
        self.transport = self
        self.reader = asyncio.StreamReader()
        self.reader.set_transport(cast("asyncio.ReadTransport", self))
        self.has_protocol = True
        self.closing = self.aborted = False
        self.waiting: asyncio.Future[None] | None = None

    def _after_abort(self, use: str) -> None:
        if self.aborted:
            self.events.append(f"{self.name}: {use} after the abort")

    def pause_reading(self) -> None:
        self._after_abort("pause_reading")

    def resume_reading(self) -> None:
        self._after_abort("resume_reading")
        if not self.has_protocol:
            raise AttributeError("'NoneType' object has no attribute '_resume_reading'")

    def write(self, data: bytes) -> None:
        self._after_abort("write")

    async def drain(self) -> None:
        self._after_abort("drain")
        if self.aborted:
            raise ConnectionResetError("Connection lost")
        if not self.full:
            return
        self.waiting = asyncio.get_running_loop().create_future()
        await self.waiting

    def close(self) -> None:
        self._after_abort("close")
        if self.tls and self.closing:
            self.has_protocol = False
        self.closing = True
        self.events.append(f"{self.name} closed")

    def abort(self) -> None:
        self.events.append(f"{self.name} aborted")
        self.closing = self.aborted = True
        asyncio.get_running_loop().call_soon(self._lost)

    def _lost(self) -> None:
        self.reader.feed_eof()
        if self.waiting is not None and not self.waiting.done():
            self.waiting.set_result(None)


@pytest.mark.parametrize(
    "ending",
    [
        "idle",
        "one side ended, then idle",
        "cancelled",
        "cancelled twice",
        "pump failed",
        "watcher failed",
    ],
)
def test_both_pumps_stop_before_a_connection_is_aborted(
    monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    # The client reads nothing: the pump from the node waits on its write to
    # the client, with the node's reader paused and more than a chunk in it.
    # Were the sides aborted with the pumps still running, the abort would end
    # the client's reader, its pump would close the aborted TLS side, and the
    # other pump, woken from its write, would read on and resume reading on a
    # transport without its protocol: an AttributeError, every time. Both
    # pumps are stopped first, whether the connection is idle (also after the
    # client's side ended), its task is cancelled (also again while its pumps
    # stop), or a pump or the watcher fails, and nothing touches a side after
    # its abort.
    events: list[str] = []
    limit = 2**16  # asyncio.StreamReader's default limit

    async def run() -> None:
        client = Side("client", events, tls=False, full=True)
        node = Side("node", events, tls=True)
        # Paused, and a chunk read leaves more than the limit.
        node.reader.feed_data(b"x" * (2 * limit + 1))
        idle, now = asyncio.Event(), [0.0]

        async def connected(*args: Any, **kwargs: Any) -> tuple[Side, Side]:
            return node.reader, node  # type: ignore[return-value]

        async def sleep(seconds: float) -> None:
            await idle.wait()
            if ending == "watcher failed":
                raise RuntimeError("unexpected")
            now[0] += seconds

        monkeypatch.setattr(asyncio, "open_connection", connected)
        monkeypatch.setattr(forwarder, "is_peer", lambda *_: True)
        task = asyncio.ensure_future(
            forwarder.forward(
                client.reader,
                cast("asyncio.StreamWriter", client),
                config=forwarder.Config(remote=PEER_HOST),
                context=cast("ssl.SSLContext", None),
                fingerprint="",
                port=1,
                idle_timeout=300,
                clock=lambda: now[0],
                sleep=sleep,
            )
        )
        for _ in range(10):
            await asyncio.sleep(0)
        assert client.waiting is not None, "the pump from the node is not waiting on its write"
        assert not client.waiting.done()
        if ending.startswith("cancelled"):
            task.cancel()
            if ending == "cancelled twice":
                await asyncio.sleep(0)  # the task now waits for its pumps to stop
                task.cancel()
        elif ending == "one side ended, then idle":
            client.reader.feed_eof()
            for _ in range(10):
                await asyncio.sleep(0)
            assert events == ["node closed"]
            idle.set()
        elif ending == "pump failed":
            client.reader.set_exception(RuntimeError("unexpected"))
        else:
            idle.set()
        done, _ = await asyncio.wait({task}, timeout=5)
        assert done, "the connection's task did not end"
        if ending.endswith("idle"):
            assert task.result() is None
        elif ending.startswith("cancelled"):
            assert task.cancelled()
        else:
            with pytest.raises(RuntimeError, match="unexpected"):
                task.result()
        for _ in range(10):
            await asyncio.sleep(0)

    asyncio.run(run())
    assert not [e for e in events if "after the abort" in e]
    assert events[-2:] == ["client aborted", "node aborted"]
    assert sorted(events[:-2]) == ["client closed", "node closed"]


@pytest.mark.parametrize("watcher", ["waits", "fails at once"])
def test_a_connection_whose_both_sides_end_is_not_aborted(
    monkeypatch: pytest.MonkeyPatch, watcher: str
) -> None:
    # Both sides end by themselves: each pump closes the other side, the
    # watcher is cancelled, and nothing is aborted (an abort would drop data
    # still on its way to the client). A watcher that failed meanwhile, in
    # the same round as the pumps' end, still has its error raised.
    events: list[str] = []

    async def run() -> None:
        client = Side("client", events, tls=False)
        node = Side("node", events, tls=True)

        async def connected(*args: Any, **kwargs: Any) -> tuple[Side, Side]:
            return node.reader, node  # type: ignore[return-value]

        async def sleep(seconds: float) -> None:
            if watcher == "fails at once":
                raise RuntimeError("unexpected")
            await asyncio.Event().wait()

        monkeypatch.setattr(asyncio, "open_connection", connected)
        monkeypatch.setattr(forwarder, "is_peer", lambda *_: True)
        node.reader.feed_data(b"answer")
        node.reader.feed_eof()
        client.reader.feed_eof()
        ended = asyncio.wait_for(
            forwarder.forward(
                client.reader,
                cast("asyncio.StreamWriter", client),
                config=forwarder.Config(remote=PEER_HOST),
                context=cast("ssl.SSLContext", None),
                fingerprint="",
                port=1,
                idle_timeout=300,
                clock=lambda: 0.0,
                sleep=sleep,
            ),
            5,
        )
        if watcher == "waits":
            await ended
        else:
            with pytest.raises(RuntimeError, match="unexpected"):
                await ended

    asyncio.run(run())
    assert sorted(events) == ["client closed", "node closed"]


@pytest.mark.parametrize("key", ["idle_timeout", "control_idle_timeout"])
@pytest.mark.parametrize("value", ["1560", 0, -1, True, None, math.nan, math.inf])
def test_the_forwarder_refuses_an_idle_timeout_that_is_not_seconds(
    tmp_path: Path, key: str, value: object
) -> None:
    path = tmp_path / "forwarder.json"
    path.write_text(
        json.dumps({"remote": "pinka-gpu", key: value})
    )  # NaN, Infinity as JSON reads them
    with pytest.raises(ValueError, match=f"{key} must be a positive number"):
        forwarder.Config.load(path)


def test_the_forwarder_takes_idle_timeouts_in_seconds(tmp_path: Path) -> None:
    path = tmp_path / "forwarder.json"
    path.write_text(
        json.dumps({"remote": "pinka-gpu", "idle_timeout": 12.5, "control_idle_timeout": 90})
    )
    config = forwarder.Config.load(path)
    assert (config.idle_timeout, config.control_idle_timeout) == (12.5, 90)
    path.write_text(json.dumps({"remote": "pinka-gpu"}))  # an older file: the defaults
    config = forwarder.Config.load(path)
    assert (config.idle_timeout, config.control_idle_timeout) == (300.0, 1560.0)


@needs_openssl
def test_a_new_connection_fails_within_the_connect_timeout(
    lab_and_node: tuple[tuple[Path, Path], tuple[Path, Path]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A node that takes the TCP connection but never answers TLS: the
    # forwarder gives up after its connect timeout, not before, and closes the
    # client's side.
    assert forwarder.CONNECT_TIMEOUT == 15.0
    monkeypatch.setattr(forwarder, "CONNECT_TIMEOUT", 0.5)
    lab, node = lab_and_node
    peer = FakePeer(node, lab[0], handshake=False)
    try:
        with running_forwarder(peer_config(lab, node, peer)):
            started = time.monotonic()  # before the forwarder can take the connection
            with connect(peer.port) as conn:
                assert is_closed(conn)
                assert 0.4 <= time.monotonic() - started < 4
            assert peer.held, "the forwarder never dialed the node"
    finally:
        peer.close()

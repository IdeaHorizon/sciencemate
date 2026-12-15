"""No terminal can disappear into the gap between hello and live forwarding."""

import json
import select
import socket
import threading

import platform_runtime


def test_replay_begins_only_after_sink_is_bound_and_hello_precedes_live_records():
    binding = threading.Event()
    ready = threading.Event()

    def bind(writer):
        if writer is not None:
            binding.set()
            ready.wait(5)
            writer.write('{"type":"result"}\n')
            writer.flush()

    src = platform_runtime.TcpLoopbackRequestSource("127.0.0.1", 0, bind, "fixture")
    try:
        with socket.create_connection(src._server.getsockname()[:2], timeout=5) as client:
            client.sendall(b'{"op":"hello","spawn_token":"fixture"}\n')
            assert binding.wait(5)
            assert not select.select([client], [], [], 0.05)[0], (
                "acknowledged before attaching sink"
            )
            ready.set()
            with client.makefile("r") as stream:
                hello = json.loads(stream.readline())
                assert hello["type"] == "hello_ok" and hello["observer_id"]
                assert json.loads(stream.readline())["type"] == "result"
    finally:
        ready.set()
        src.close()

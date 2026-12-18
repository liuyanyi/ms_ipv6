"""Local-only sync protocol fixture."""

import sys

import httpx
import pytest

from ms_io.cli import main

from .hub import Hub


@pytest.fixture
def peer(monkeypatch):
    """Set isolated provider origins, tokens and an in-memory transport."""
    monkeypatch.setenv("HF_ENDPOINT", "https://hf.test")
    monkeypatch.setenv("MODELSCOPE_ENDPOINT", "https://ms.test")
    monkeypatch.delenv("MODELSCOPE_LFS_ENDPOINT", raising=False)
    monkeypatch.setenv("HF_TOKEN", "hf-secret")
    monkeypatch.setenv("MODELSCOPE_API_TOKEN", "ms-secret")
    hub = Hub()
    with httpx.Client(transport=httpx.MockTransport(hub)) as client:
        yield hub, client


client_factory = httpx.Client


@pytest.fixture
def cli(peer, monkeypatch, capsys):
    """Route every CLI invocation through a fresh connection to the same peer."""
    hub, _ = peer
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client_factory(transport=httpx.MockTransport(hub))
    )

    def invoke(*args, exit_code=0, capture=False):
        monkeypatch.setattr(sys, "argv", ["ms-io", *args])
        if exit_code:
            with pytest.raises(SystemExit) as stopped:
                main()
            assert stopped.value.code == exit_code
        else:
            main()
        output = capsys.readouterr()
        return output if capture else output.out

    return invoke

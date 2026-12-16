"""Local-only sync protocol fixture."""

import httpx
import pytest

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

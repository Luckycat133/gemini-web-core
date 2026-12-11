"""Apply request-local SDK policy when reading existing media."""

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from typing import Any


@contextmanager
def client_readback_scope(client: Any) -> Iterator[None]:
    """Use a client's request-local media read policy without changing legacy clients."""
    factory = getattr(client, "media_readback_scope", None)
    with factory() if callable(factory) else nullcontext():
        yield

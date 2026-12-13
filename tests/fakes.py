"""Shared test doubles."""

from __future__ import annotations

from typing import List


class FakeSpeaker:
    """Records what would have been played; drain() returns at once."""

    def __init__(self) -> None:
        self.writes: List[bytes] = []
        self.cleared = 0
        self.started = False
        self.stopped = False
        self.pending_ms = 0

    async def start(self) -> None:
        self.started = True

    def write(self, data: bytes) -> None:
        self.writes.append(data)

    def clear(self) -> int:
        self.cleared += 1
        return 0

    async def drain(self, timeout: float = 0) -> bool:
        return True

    async def stop(self) -> None:
        self.stopped = True

    @property
    def audio(self) -> bytes:
        return b"".join(self.writes)


class FakeMic:
    """Yields N frames of mu-law 'speech' then ends."""

    def __init__(self, frames: int = 400, delay: float = 0.0005) -> None:
        self.frames = frames
        self.delay = delay
        self.closed = False

    async def chunks(self):
        import asyncio

        for _ in range(self.frames):
            yield b"\x7f" * 160
            await asyncio.sleep(self.delay)

    async def close(self) -> None:
        self.closed = True

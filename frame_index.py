"""Compact frame indexes for project saves."""

from array import array
from base64 import b64decode, b64encode
from bisect import bisect_left
from dataclasses import dataclass
from itertools import accumulate, chain, islice
import sys
import zlib


def source_signature(source):
    stat = source.path.stat()
    return stat.st_size, stat.st_mtime_ns, source.video["index"], source.origin, source.duration


@dataclass(frozen=True)
class FrameIndex:
    frames: tuple[int, ...]
    keyframes: tuple[int, ...]
    signature: tuple[int, ...] | None = None

    def to_data(self, path):
        if self.signature is None:
            return None
        try:
            stat = path.stat()
        except OSError:
            return None
        if (stat.st_size, stat.st_mtime_ns) != self.signature[:2]:
            return None
        return {
            "version": 1,
            "source": list(self.signature),
            "frames": encode_points(self.frames),
            "keyframes": encode_points(self.keyframes),
        }

    @classmethod
    def from_data(cls, data, source):
        if not isinstance(data, dict) or data.get("version") != 1:
            return None
        try:
            signature = source_signature(source)
            if data.get("source") != list(signature):
                return None
            max_count = min(signature[0], source.duration)
            frames = decode_points(data.get("frames"), source.duration, max_count)
            keys = decode_points(data.get("keyframes"), source.duration, len(frames))
            if not frames:
                return None
            if keys != frames:
                for key in keys:
                    position = bisect_left(frames, key)
                    if position == len(frames) or frames[position] != key:
                        return None
            return cls(frames, keys, signature)
        except (OSError, ValueError, OverflowError, zlib.error):
            return None


def encode_points(points):
    deltas = array("Q", (current - previous for previous, current in zip(chain((0,), points), points)))
    if sys.byteorder != "little":
        deltas.byteswap()
    return {"count": len(deltas), "data": b64encode(zlib.compress(deltas, level=3)).decode("ascii")}


def decode_points(data, duration, max_count):
    if not isinstance(data, dict):
        raise ValueError("Invalid frame index.")
    count, payload = data.get("count"), data.get("data")
    if type(count) is not int or not 0 <= count <= max_count or not isinstance(payload, str):
        raise ValueError("Invalid frame index.")
    deltas = array("Q")
    size = count * deltas.itemsize
    decoder = zlib.decompressobj()
    raw = decoder.decompress(b64decode(payload, validate=True), size + 1)
    if len(raw) != size or not decoder.eof or decoder.unused_data:
        raise ValueError("Invalid frame index data.")
    deltas.frombytes(raw)
    if sys.byteorder != "little":
        deltas.byteswap()
    if 0 in islice(deltas, 1, None):
        raise ValueError("Invalid frame timestamp order.")
    points = tuple(accumulate(deltas))
    if points and points[-1] >= duration:
        raise ValueError("Frame timestamp exceeds source duration.")
    return points

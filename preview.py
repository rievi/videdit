"""Asynchronous FFmpeg preview with bounded video and audio buffers."""

from bisect import bisect_right
from collections import OrderedDict
from queue import Empty, Full, Queue
import subprocess
from threading import Event, Lock, Thread
from time import monotonic

import pygame

try:
    import av
except ImportError:
    av = None

from media import FFMPEG, PROCESS_FLAGS, seconds
from timeline import SECOND


SIZE = (768, 432)
FRAME_BYTES = SIZE[0] * SIZE[1] * 3
STILL_CACHE_SIZE = 48
FPS = 24
AUDIO_RATE = 48_000
AUDIO_BYTES = AUDIO_RATE * 4 // 20  # 50 ms of signed 16-bit stereo.
VIDEO_FILTER = ("scale=768:432:force_original_aspect_ratio=decrease:force_divisible_by=2,"
                "pad=768:432:(ow-iw)/2:(oh-ih)/2,setsar=1")
TRANSPORT_EXTENSIONS = {".ts", ".mts", ".m2t", ".m2ts"}


def native_still(media, start, position, keyframe, exact, cancelled):
    if cancelled.is_set():
        return None
    target = position + media.origin
    try:
        with av.open(str(media.path)) as container:
            if container.format.name == "mpegts":
                return None
            stream = container.streams[media.video["index"]]
            if stream.type != "video" or not stream.time_base:
                return None
            codec = stream.codec_context
            if keyframe:
                codec.thread_count = 1
                codec.skip_frame = "NONKEY"
            else:
                codec.thread_count = 4
                codec.thread_type = "AUTO"
            if start:
                offset = round((start + media.origin) / (SECOND * stream.time_base))
                container.seek(offset, stream=stream)
            for packet in container.demux(stream):
                if cancelled.is_set():
                    return None
                for frame in packet.decode():
                    if frame.pts is None or frame.time_base is None:
                        continue
                    timestamp = round(frame.pts * frame.time_base * SECOND)
                    if timestamp < target - 2:
                        continue
                    if cancelled.is_set() or frame.rotation or (exact and timestamp > target + 2):
                        return None
                    return scale_native_still(frame)
    except (av.FFmpegError, OSError, ValueError, IndexError):
        return None
    return None


def scale_native_still(frame):
    graph = av.filter.Graph()
    graph.threads = 1
    nodes = [graph.add_buffer(template=frame)]
    for spec in VIDEO_FILTER.split(","):
        name, _, options = spec.partition("=")
        nodes.append(graph.add(name, options))
    nodes.extend([graph.add("format", "pix_fmts=rgb24"), graph.add("buffersink")])
    graph.link_nodes(*nodes)
    graph.push(frame)
    plane = graph.pull().planes[0]
    row_bytes = SIZE[0] * 3
    data = memoryview(plane)
    if plane.line_size == row_bytes:
        return bytes(data[:FRAME_BYTES])
    return b"".join(data[start:start + row_bytes]
                    for start in range(0, plane.line_size * SIZE[1], plane.line_size))


class Decoder:
    def __init__(self, args, chunk_size, limit, retry=None, *, decode=None):
        self.chunks = Queue(maxsize=limit)
        self.cancelled = Event()
        self.done = Event()
        self.lock = Lock()
        self.process = None
        self.worker = Thread(target=self.read, args=(args, chunk_size, retry, decode), daemon=True)
        self.worker.start()

    def read(self, args, chunk_size, retry, decode):
        try:
            if decode is not None:
                data = decode(self.cancelled)
                if data is not None and len(data) == chunk_size and not self.cancelled.is_set():
                    self.chunks.put_nowait(data)
                    return
            if not self.read_process(args, chunk_size) and retry is not None:
                self.read_process(retry, chunk_size)
        except OSError:
            pass
        finally:
            self.done.set()

    def read_process(self, args, chunk_size):
        with self.lock:
            if self.cancelled.is_set():
                return False
            self.process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL, creationflags=PROCESS_FLAGS)
        received = False
        with self.process:
            while not self.cancelled.is_set():
                data = self.process.stdout.read(chunk_size)
                if not data:
                    break
                while not self.cancelled.is_set():
                    try:
                        self.chunks.put(data, timeout=0.05)
                        received = True
                        break
                    except Full:
                        continue
        return received

    def take(self):
        try:
            return self.chunks.get_nowait()
        except Empty:
            return None

    def stop(self):
        with self.lock:
            self.cancelled.set()
            if self.process is not None and self.process.poll() is None:
                self.process.kill()


class Preview:
    def __init__(self):
        self.video = self.audio = None
        self.frame = None
        self.clock = None
        self.frame_index = -1
        self.length = 0
        self.stills = OrderedDict()
        self.still_jobs = {}
        self.still = None
        self.still_failed = False
        self.warm_stills = ()
        self.channel = pygame.mixer.Channel(0) if pygame.mixer.get_init() else None

    def stop_playback(self):
        for decoder in (self.video, self.audio):
            if decoder is not None:
                decoder.stop()
        self.video = self.audio = self.clock = None
        if self.channel is not None:
            self.channel.stop()

    def stop(self, clear=False):
        self.stop_playback()
        for decoder in self.still_jobs.values():
            decoder.stop()
        self.still_jobs.clear()
        self.still = None
        self.warm_stills = ()
        if clear:
            self.frame = None

    def discard(self, paths):
        if self.still is not None and self.still[0] in paths:
            self.stop(clear=True)
        for key in tuple(self.stills):
            if key[0] in paths:
                del self.stills[key]

    def show(self, media, position, *, index=None, warm=False):
        self.stop_playback()
        target = media, position, index
        key = self.still_key(target)
        if key == self.still and not self.still_failed:
            if key in self.stills:
                self.frame = self.stills[key]
            return
        self.still = key
        self.still_failed = False
        self.warm_stills = ()
        if warm and index is not None:
            keys = index.keyframes
            after = bisect_right(keys, position)
            before = after - 1
            if before >= 0 and keys[before] == position:
                before -= 1
            neighbors = keys[max(0, before):before + 1] + keys[after:after + 1]
            self.warm_stills = tuple((media, neighbor, index) for neighbor in neighbors)
        pending = {key}
        if key in self.stills:
            pending.update(self.still_key(still) for still in self.warm_stills)
        for obsolete in self.still_jobs.keys() - pending:
            self.still_jobs.pop(obsolete).stop()
        if key in self.stills:
            self.stills.move_to_end(key)
            self.frame = self.stills[key]
            self.warm_cache()
        else:
            self.load_still(target)

    @staticmethod
    def still_key(target):
        media, position, index = target
        return media.path, position, index is not None

    def load_still(self, target):
        key = self.still_key(target)
        if key in self.stills or key in self.still_jobs:
            return
        media, position, index = target
        start = position
        keyframe = False
        retry = None
        timestamp = position + media.origin
        selection = f"select='gte(t,{seconds(timestamp - 2)})'"
        if index is not None:
            keys = index.keyframes
            before = bisect_right(keys, position) - 1
            start = keys[before] if before >= 0 else 0
            keyframe = before >= 0 and start == position
            # Keep the selected PTS exact even when a demuxer lands in the next GOP.
            selection = (f"trim=end={seconds(timestamp + 100_000)},"
                         f"select='between(t,{seconds(timestamp - 2)},{seconds(timestamp + 2)})'")
            earlier = keys[before - 1] if before > 0 else 0
            if start > 0 or keyframe:
                retry = self.still_args(media, earlier, selection, keyframe=False)
        args = self.still_args(media, start + 2, selection, keyframe=keyframe)
        decode = None
        if (av is not None and media.path.suffix.lower() not in TRANSPORT_EXTENSIONS
                and (index is not None or position == 0)):
            if not any(data.get("side_data_type") == "Display Matrix"
                       for data in media.video.get("side_data_list", ())):
                decode = lambda cancelled: native_still(media, start, position, keyframe,
                                                        index is not None, cancelled)
        self.still_jobs[key] = Decoder(args, FRAME_BYTES, 1, retry, decode=decode)

    @staticmethod
    def still_args(media, start, selection, *, keyframe):
        seek = ["-ss", seconds(start)] if start > 2 else []
        fast = ["-skip_frame", "nokey"] if keyframe else []
        return [*FFMPEG, "-copyts", "-noaccurate_seek", *seek, *fast,
                "-i", str(media.path), "-map", f"0:{media.video['index']}", "-an", "-sn",
                "-frames:v", "1", "-vf", f"{selection},{VIDEO_FILTER}", "-fps_mode", "passthrough",
                "-threads", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"]

    def warm_cache(self):
        for still in self.warm_stills:
            self.load_still(still)
        self.warm_stills = ()

    def update_still(self):
        for key, decoder in tuple(self.still_jobs.items()):
            frame = decoder.take()
            if frame is not None and len(frame) == FRAME_BYTES:
                self.stills[key] = pygame.image.frombytes(frame, SIZE, "RGB")
                if len(self.stills) > STILL_CACHE_SIZE:
                    self.stills.popitem(last=False)
                del self.still_jobs[key]
                if key == self.still:
                    self.frame = self.stills[key]
                    self.warm_cache()
            elif decoder.done.is_set() and decoder.chunks.empty():
                del self.still_jobs[key]
                if key == self.still:
                    self.still_failed = True

    def start(self, media, start, length, index=None):
        self.stop()
        self.length = length
        self.frame_index = -1
        seek = start
        if index is not None:
            key = bisect_right(index.keyframes, start) - 1
            seek = index.keyframes[key] if key >= 0 else 0
        offset = start - seek
        base = [*FFMPEG, "-ss", seconds(seek), "-i", str(media.path)]
        video = [*base, "-map", f"0:{media.video['index']}", "-an", "-sn", "-t", seconds(length)]
        filters = f"fps={FPS}:start_time=0:round=up,{VIDEO_FILTER}"
        if offset:
            filters = f"trim=start={seconds(max(0, offset - 2))},setpts=PTS-STARTPTS,{filters}"
        video += ["-vf", filters, "-threads", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"]
        self.video = Decoder(video, FRAME_BYTES, 8)
        if length and self.channel is not None and media.audio_preview is not None:
            audio = [*base, "-t", seconds(length), "-map", f"0:{media.audio_preview}", "-vn", "-sn"]
            if offset:
                audio += ["-af", f"atrim=start={seconds(offset)},asetpts=PTS-STARTPTS"]
            audio += ["-ac", "2", "-ar", str(AUDIO_RATE), "-f", "s16le", "pipe:1"]
            self.audio = Decoder(audio, AUDIO_BYTES, 6)

    @property
    def loading(self):
        if self.still is not None:
            return self.still in self.still_jobs
        return self.video is not None and self.frame_index < 0 and not self.failed

    @property
    def failed(self):
        if self.still is not None:
            return self.still_failed
        return (self.video is not None and self.frame_index < 0 and self.video.done.is_set()
                and self.video.chunks.empty())

    def update(self):
        if self.video is None:
            self.update_still()
            return 0
        if self.length and self.clock is None:
            if self.audio is not None and self.audio.chunks.empty() and not self.audio.done.is_set():
                return 0

        now = monotonic()
        elapsed = 0 if self.clock is None else round((now - self.clock) * SECOND)
        target = elapsed * FPS // SECOND
        latest = None
        while self.frame_index < target:
            frame = self.video.take()
            if frame is None or len(frame) != FRAME_BYTES:
                break
            self.frame_index += 1
            latest = frame
        if latest is not None:
            self.frame = pygame.image.frombytes(latest, SIZE, "RGB")
            if self.clock is None:
                self.clock = now

        if self.audio is not None and self.clock is not None and self.channel.get_queue() is None:
            samples = self.audio.take()
            if samples:
                self.channel.queue(pygame.mixer.Sound(buffer=samples))
        return min(elapsed, self.length)

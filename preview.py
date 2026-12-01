"""Asynchronous FFmpeg preview with bounded video and audio buffers."""

from bisect import bisect_right
from collections import OrderedDict
from fractions import Fraction
from pathlib import Path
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
from preferences import NORMAL_SPEED_STEPS, PreviewBackend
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
MF_PREVIEW = Path(__file__).resolve().with_name("mf-preview.exe")
if not MF_PREVIEW.is_file():
    MF_PREVIEW = MF_PREVIEW.parent / "build" / MF_PREVIEW.name


def audio_tempo_filters(speed_steps):
    rate = Fraction(speed_steps, NORMAL_SPEED_STEPS)
    filters = []
    while rate > 2:
        filters.append("atempo=2")
        rate /= 2
    while rate < Fraction(1, 2):
        filters.append("atempo=0.5")
        rate *= 2
    if rate != 1:
        filters.append(f"atempo={float(rate):.12g}")
    return filters


def media_foundation_still(media, position, keyframe, exact, cancelled):
    # The Source Reader can return misaligned samples with reordering or unfamiliar timelines.
    if (cancelled.is_set() or not MF_PREVIEW.is_file() or media.origin != 0
            or media.video.get("has_b_frames") != 0
            or media.video.get("codec_name") not in {"h264", "hevc"}
            or media.path.suffix.lower() not in {".mp4", ".m4v", ".mov", ".mkv"}
            or media.video.get("field_order") not in {None, "progressive", "unknown"}):
        return None
    width, height = media.resolution
    factor = min(SIZE[0] / width, SIZE[1] / height)
    width = max(2, round(width * factor / 2) * 2)
    height = max(2, round(height * factor / 2) * 2)
    seek = position + 5_000 if position and keyframe else position
    args = [str(MF_PREVIEW), str(media.path), str(position * 10), str(seek * 10),
            str(int(exact)), str(width), str(height)]
    try:
        with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, creationflags=PROCESS_FLAGS) as process:
            deadline = monotonic() + 2
            while not cancelled.is_set() and monotonic() < deadline:
                try:
                    data, _ = process.communicate(timeout=0.05)
                except subprocess.TimeoutExpired:
                    continue
                return data if process.returncode == 0 and len(data) == FRAME_BYTES else None
            if process.poll() is None:
                process.kill()
    except OSError:
        pass
    return None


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
        self.backend = "FFmpeg"
        self.worker = Thread(target=self.read, args=(args, chunk_size, retry, decode), daemon=True)
        self.worker.start()

    def read(self, args, chunk_size, retry, decode):
        try:
            if decode is not None:
                result = decode(self.cancelled)
                if result is not None:
                    data, backend = result
                    if len(data) == chunk_size and not self.cancelled.is_set():
                        self.backend = backend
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
        self.frame_backend = None
        self.clock = None
        self.frame_index = -1
        self.length = 0
        self.speed_steps = NORMAL_SPEED_STEPS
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
            self.frame_backend = None

    def discard(self, paths):
        if self.still is not None and self.still[0] in paths:
            self.stop(clear=True)
        for key in tuple(self.stills):
            if key[0] in paths:
                del self.stills[key]

    def show(self, media, position, *, index=None, warm=False, backend=PreviewBackend.PYAV):
        self.stop_playback()
        target = media, position, index, backend
        key = self.still_key(target)
        if key == self.still and not self.still_failed:
            if key in self.stills:
                self.frame, self.frame_backend = self.stills[key]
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
            self.warm_stills = tuple((media, neighbor, index, backend) for neighbor in neighbors)
        pending = {key}
        if key in self.stills:
            pending.update(self.still_key(still) for still in self.warm_stills)
        for obsolete in self.still_jobs.keys() - pending:
            self.still_jobs.pop(obsolete).stop()
        if key in self.stills:
            self.stills.move_to_end(key)
            self.frame, self.frame_backend = self.stills[key]
            self.warm_cache()
        else:
            self.load_still(target)

    @staticmethod
    def still_key(target):
        media, position, index, backend = target
        return media.path, position, index is not None, backend

    def load_still(self, target):
        key = self.still_key(target)
        if key in self.stills or key in self.still_jobs:
            return
        media, position, index, backend = target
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
        rotated = any(data.get("side_data_type") == "Display Matrix"
                      for data in media.video.get("side_data_list", ()))
        if not rotated and (index is not None or position == 0):
            def decode(cancelled):
                if backend is PreviewBackend.MEDIA_FOUNDATION:
                    data = media_foundation_still(media, position, keyframe, index is not None, cancelled)
                    if data is not None:
                        return data, backend.value
                if av is not None and media.path.suffix.lower() not in TRANSPORT_EXTENSIONS:
                    data = native_still(media, start, position, keyframe, index is not None, cancelled)
                    if data is not None:
                        return data, PreviewBackend.PYAV.value
                return None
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
                self.stills[key] = pygame.image.frombytes(frame, SIZE, "RGB"), decoder.backend
                if len(self.stills) > STILL_CACHE_SIZE:
                    self.stills.popitem(last=False)
                del self.still_jobs[key]
                if key == self.still:
                    self.frame, self.frame_backend = self.stills[key]
                    self.warm_cache()
            elif decoder.done.is_set() and decoder.chunks.empty():
                del self.still_jobs[key]
                if key == self.still:
                    self.still_failed = True

    def start(self, media, start, length, index=None, *, speed_steps=NORMAL_SPEED_STEPS):
        self.stop()
        self.length = length
        self.speed_steps = speed_steps
        self.frame_index = -1
        seek = start
        if index is not None:
            key = bisect_right(index.keyframes, start) - 1
            seek = index.keyframes[key] if key >= 0 else 0
        offset = start - seek
        base = [*FFMPEG, "-ss", seconds(seek), "-i", str(media.path)]
        wall_length = length * NORMAL_SPEED_STEPS // speed_steps
        single_frame = wall_length * FPS < SECOND
        retimed = speed_steps != NORMAL_SPEED_STEPS
        video = [*base, "-map", f"0:{media.video['index']}", "-an", "-sn"]
        filters = []
        if offset or (retimed and not single_frame):
            trim = f"trim=start={seconds(max(0, offset - 2))}"
            if retimed and not single_frame:
                trim += f":end={seconds(offset + length)}"
            filters.extend([trim, "setpts=PTS-STARTPTS"])
        if single_frame:
            video += ["-frames:v", "1"]
        else:
            video += ["-t", seconds(wall_length)]
            if retimed:
                filters.append(f"setpts=PTS*{NORMAL_SPEED_STEPS}/{speed_steps}")
            filters.append(f"fps={FPS}:start_time=0:round=up")
        filters.append(VIDEO_FILTER)
        video += ["-vf", ",".join(filters), "-threads", "1", "-pix_fmt", "rgb24",
                  "-f", "rawvideo", "pipe:1"]
        self.video = Decoder(video, FRAME_BYTES, 8)
        if wall_length and (not single_frame or not retimed) and self.channel is not None and media.audio_preview is not None:
            audio = [*base, "-t", seconds(wall_length), "-map", f"0:{media.audio_preview}", "-vn", "-sn"]
            if offset or retimed:
                filters = [f"atrim=start={seconds(offset)}:end={seconds(offset + length)}", "asetpts=PTS-STARTPTS"]
                filters.extend(audio_tempo_filters(speed_steps))
                if retimed:
                    # A tempo filter can shorten the last audio block on a short span.
                    filters.append(f"apad=whole_dur={seconds(wall_length)}")
                audio += ["-af", ",".join(filters)]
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
        return min(elapsed * self.speed_steps // NORMAL_SPEED_STEPS, self.length)

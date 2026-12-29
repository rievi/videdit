"""Asynchronous FFmpeg preview with bounded video and audio buffers."""

from bisect import bisect_left, bisect_right
from collections import OrderedDict
from dataclasses import dataclass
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

from media import FFMPEG, PROCESS_FLAGS, Media, seconds
from preferences import DEFAULT_PREVIEW_SIZE, NORMAL_SPEED_STEPS, PreviewBackend
from timeline import SECOND


SIZE = DEFAULT_PREVIEW_SIZE
FRAME_BYTES = SIZE[0] * SIZE[1] * 3
STILL_CACHE_SIZE = 48
MAX_PREDICTED_STILLS = 12
FPS = 24
AUDIO_RATE = 48_000
AUDIO_BYTES = AUDIO_RATE * 4 // 20  # 50 ms of signed 16-bit stereo.
PLAYBACK_PREPARE_DELAY = 0.18
NEXT_CLIP_LOOKAHEAD = 2 * SECOND
TRANSPORT_EXTENSIONS = {".ts", ".mts", ".m2t", ".m2ts"}
MF_PREVIEW = Path(__file__).resolve().with_name("mf-preview.exe")
if not MF_PREVIEW.is_file():
    MF_PREVIEW = MF_PREVIEW.parent / "build" / MF_PREVIEW.name


def video_filter(size):
    width, height = size
    return (f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1")


VIDEO_FILTER = video_filter(SIZE)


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


def media_foundation_supported(media):
    # The Source Reader can return misaligned samples with reordering or unfamiliar timelines.
    return (MF_PREVIEW.is_file() and media.origin == 0 and media.video.get("has_b_frames") == 0
            and media.video.get("codec_name") in {"h264", "hevc"}
            and media.path.suffix.lower() in {".mp4", ".m4v", ".mov", ".mkv"}
            and media.video.get("field_order") in {None, "progressive", "unknown"})


class PyAVReader:
    def __init__(self, media, keyframes):
        self.container = av.open(str(media.path))
        self.media = media
        self.frames = self.anchor = self.last = None
        self.usable = True
        try:
            container = self.container
            if container.format.name == "mpegts":
                raise ValueError("Transport stream requires the FFmpeg preview.")
            self.stream = container.streams[media.video["index"]]
            if self.stream.type != "video" or not self.stream.time_base:
                raise ValueError("Video stream has no usable time base.")
            codec = self.stream.codec_context
            if keyframes:
                codec.thread_count = 1
                codec.skip_frame = "NONKEY"
            else:
                codec.thread_count = 4
                codec.thread_type = "AUTO"
        except (av.FFmpegError, OSError, ValueError, IndexError):
            self.close()
            raise

    def read(self, start, position, exact, size, cancelled):
        if self.frames is None or self.last is None or position <= self.last or start != self.anchor:
            if self.frames is not None or start:
                self.frames = None
                offset = round((start + self.media.origin) / (SECOND * self.stream.time_base))
                self.container.seek(offset, stream=self.stream)
            self.frames = self.decoded_frames()
            self.anchor = start
            self.last = None
        for frame in self.frames:
            if frame is None or frame.pts is None or frame.time_base is None:
                if cancelled.is_set():
                    return None
                continue
            self.last = round(frame.pts * frame.time_base * SECOND) - self.media.origin
            if cancelled.is_set():
                return None
            if self.last < position - 2:
                continue
            if frame.rotation or (exact and self.last > position + 2):
                return None
            return scale_native_still(frame, size)
        return None

    def decoded_frames(self):
        # Yield between packets so a speculative seek can be cancelled even in a long GOP.
        for packet in self.container.demux(self.stream):
            yield None
            yield from packet.decode()

    def close(self):
        self.usable = False
        self.frames = None
        self.container.close()


class MediaFoundationReader:
    def __init__(self, media, size):
        width, height = media.resolution
        factor = min(size[0] / width, size[1] / height)
        width = max(2, round(width * factor / 2) * 2)
        height = max(2, round(height * factor / 2) * 2)
        args = [str(MF_PREVIEW), "--serve", str(media.path), str(width), str(height),
                str(size[0]), str(size[1])]
        self.frame_bytes = size[0] * size[1] * 3
        self.responses = Queue()
        self.last = self.anchor = None
        self.started = False
        self.usable = True
        self.process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, creationflags=PROCESS_FLAGS)
        self.worker = Thread(target=self.receive, daemon=True)
        self.worker.start()

    def receive(self):
        try:
            while self.process.stdout.read(1) == b"\x01":
                data = self.process.stdout.read(self.frame_bytes)
                if len(data) != self.frame_bytes:
                    break
                self.responses.put(data)
        except (OSError, ValueError):
            pass
        finally:
            self.responses.put(None)

    def read(self, start, position, keyframe, exact, cancelled):
        sequential = self.last is not None and self.last < position and self.anchor == start
        if sequential or (not self.started and position == 0):
            seek = -1
        else:
            seek = (position + 5_000 if position and keyframe else position) * 10
        try:
            self.process.stdin.write(f"{position * 10} {seek} {int(exact)}\n".encode("ascii"))
            self.process.stdin.flush()
        except OSError:
            return None
        self.started = True
        deadline = monotonic() + 2
        while monotonic() < deadline:
            if cancelled.is_set():
                # Drain a nearly finished request so the next seek can reuse this reader.
                deadline = min(deadline, monotonic() + 0.1)
            try:
                data = self.responses.get(timeout=0.025)
            except Empty:
                continue
            if data is None:
                self.close()
            else:
                self.last = position if exact else None
                self.anchor = start
            return data
        self.close()
        return None

    def close(self):
        if not self.usable:
            return
        self.usable = False
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()
        self.worker.join()
        self.process.stdin.close()
        self.process.stdout.close()


class StillReaders:
    """Serializes native preview requests and retains only a small number of open readers."""

    def __init__(self):
        self.readers = OrderedDict()
        self.lock = Lock()
        self.closed = Event()
        self.cleanup = None

    def read(self, key, create, decode, cancelled):
        while not cancelled.is_set() and not self.closed.is_set():
            if self.lock.acquire(timeout=0.025):
                break
        else:
            return None
        try:
            if cancelled.is_set() or self.closed.is_set():
                return None
            reader = self.readers.get(key)
            if reader is None:
                if len(self.readers) >= 2:
                    self.readers.popitem(last=False)[1].close()
                reader = create()
                self.readers[key] = reader
            self.readers.move_to_end(key)
            try:
                data = decode(reader)
            except Exception:
                self.readers.pop(key).close()
                raise
            if data is None and (not cancelled.is_set() or not reader.usable):
                self.readers.pop(key).close()
            return data
        finally:
            self.lock.release()

    def close(self, wait=False):
        self.closed.set()
        self.cleanup = Thread(target=self.close_readers, daemon=True)
        self.cleanup.start()
        if wait:
            self.cleanup.join()

    def close_readers(self):
        with self.lock:
            for reader in self.readers.values():
                reader.close()
            self.readers.clear()


def media_foundation_still(media, position, keyframe, exact, cancelled, *, start=None, size=SIZE, readers=None):
    if cancelled.is_set() or not media_foundation_supported(media):
        return None
    owned = readers is None
    readers = readers or StillReaders()
    try:
        return readers.read(("MF", media.path, size), lambda: MediaFoundationReader(media, size),
                            lambda reader: reader.read(position if start is None else start, position,
                                                       keyframe, exact, cancelled), cancelled)
    except OSError:
        return None
    finally:
        if owned:
            readers.close(wait=True)


def native_still(media, start, position, keyframe, exact, cancelled, *, size=SIZE, readers=None, keys_only=None):
    if av is None or cancelled.is_set():
        return None
    keys_only = keyframe if keys_only is None else keys_only
    owned = readers is None
    readers = readers or StillReaders()
    try:
        key = ("PyAV", media.path, media.video["index"], keys_only)
        return readers.read(key, lambda: PyAVReader(media, keys_only),
                            lambda reader: reader.read(start, position, exact, size, cancelled), cancelled)
    except (av.FFmpegError, OSError, ValueError, IndexError):
        return None
    finally:
        if owned:
            readers.close(wait=True)


def scale_native_still(frame, size=SIZE):
    graph = av.filter.Graph()
    graph.threads = 1
    nodes = [graph.add_buffer(template=frame)]
    for spec in video_filter(size).split(","):
        name, _, options = spec.partition("=")
        nodes.append(graph.add(name, options))
    nodes.extend([graph.add("format", "pix_fmts=rgb24"), graph.add("buffersink")])
    graph.link_nodes(*nodes)
    graph.push(frame)
    plane = graph.pull().planes[0]
    row_bytes = size[0] * 3
    data = memoryview(plane)
    if plane.line_size == row_bytes:
        return bytes(data[:row_bytes * size[1]])
    return b"".join(data[start:start + row_bytes]
                    for start in range(0, plane.line_size * size[1], plane.line_size))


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


@dataclass(frozen=True)
class PlaybackRequest:
    media: Media
    start: int
    end: int
    seek: int
    speed_steps: int

    @classmethod
    def create(cls, media, start, length, index=None, speed_steps=NORMAL_SPEED_STEPS):
        seek = start
        if index is not None:
            key = bisect_right(index.keyframes, start) - 1
            seek = index.keyframes[key] if key >= 0 else 0
        return cls(media, start, start + length, seek, speed_steps)

    @property
    def length(self):
        return self.end - self.start

    @property
    def wall_length(self):
        return self.length * NORMAL_SPEED_STEPS // self.speed_steps


class PlaybackSession:
    """An open video/audio stream and its position on the original playback clock."""

    def __init__(self, request, size, with_audio):
        self.request = request
        self.size = size
        self.frame_bytes = size[0] * size[1] * 3
        self.frame = None
        self.frame_index = -1
        self.display_index = -1
        self.video_history = OrderedDict()
        self.history_limit = max(2, min(4, 4 * FRAME_BYTES // self.frame_bytes))
        self.elapsed = 0
        self.clock = None
        self.audio_paused = False
        self.audio_read = 0
        self.audio_history = b""
        self.audio_replay = b""
        self.video, self.audio = self.open_decoders(with_audio)

    def open_decoders(self, with_audio):
        request = self.request
        media = request.media
        offset = request.start - request.seek
        speed_steps = request.speed_steps
        base = [*FFMPEG, "-ss", seconds(request.seek), "-i", str(media.path)]
        wall_length = request.wall_length
        single_frame = wall_length * FPS < SECOND
        retimed = speed_steps != NORMAL_SPEED_STEPS
        video = [*base, "-map", f"0:{media.video['index']}", "-an", "-sn"]
        filters = []
        if offset or (retimed and not single_frame):
            trim = f"trim=start={seconds(max(0, offset - 2))}"
            if retimed and not single_frame:
                trim += f":end={seconds(offset + request.length)}"
            filters.extend([trim, "setpts=PTS-STARTPTS"])
        if single_frame:
            video += ["-frames:v", "1"]
        else:
            video += ["-t", seconds(wall_length)]
            if retimed:
                filters.append(f"setpts=PTS*{NORMAL_SPEED_STEPS}/{speed_steps}")
            filters.append(f"fps={FPS}:start_time=0:round=up")
        filters.append(video_filter(self.size))
        video += ["-vf", ",".join(filters), "-threads", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"]
        video_decoder = Decoder(video, self.frame_bytes, 8)
        audio_decoder = None
        if wall_length and (not single_frame or not retimed) and with_audio and media.audio_preview is not None:
            audio = [*base, "-t", seconds(wall_length), "-map", f"0:{media.audio_preview}", "-vn", "-sn"]
            if offset or retimed:
                filters = [f"atrim=start={seconds(offset)}:end={seconds(offset + request.length)}", "asetpts=PTS-STARTPTS"]
                filters.extend(audio_tempo_filters(speed_steps))
                if retimed:
                    filters.append(f"apad=whole_dur={seconds(wall_length)}")
                audio += ["-af", ",".join(filters)]
            audio += ["-ac", "2", "-ar", str(AUDIO_RATE), "-f", "s16le", "pipe:1"]
            audio_decoder = Decoder(audio, AUDIO_BYTES, 6)
        return video_decoder, audio_decoder

    @property
    def position(self):
        request = self.request
        return min(request.end, request.start + self.elapsed * request.speed_steps // NORMAL_SPEED_STEPS)

    @property
    def remaining_wall(self):
        return max(0, self.request.wall_length - self.elapsed)

    @property
    def buffered(self):
        video_ready = self.video.done.is_set() or self.video.chunks.qsize() >= 3
        audio_ready = self.audio is None or self.audio.done.is_set() or self.audio.chunks.qsize() >= 2
        return video_ready and audio_ready

    @property
    def failed(self):
        target = self.elapsed * FPS // SECOND
        return (self.clock is None and self.frame_index < target and self.video.done.is_set()
                and self.video.chunks.empty())

    @property
    def loading(self):
        return self.clock is None and not self.failed

    def stop(self):
        for decoder in (self.video, self.audio):
            if decoder is not None:
                decoder.stop()

    def pause(self, channel):
        if self.clock is not None and self.audio is not None:
            channel.pause()
            self.audio_paused = True
        self.clock = None

    def read_audio(self):
        samples = self.audio.take()
        if samples:
            self.audio_read += len(samples)
            # Retain the samples already handed to the mixer, including its next queued sound.
            self.audio_history = (self.audio_history + samples)[-4 * AUDIO_BYTES:]
        return samples

    def take_audio(self):
        if not self.audio_replay:
            return self.read_audio()
        while len(self.audio_replay) < AUDIO_BYTES:
            samples = self.read_audio()
            if not samples:
                break
            self.audio_replay += samples
        samples, self.audio_replay = self.audio_replay[:AUDIO_BYTES], self.audio_replay[AUDIO_BYTES:]
        return samples

    def seek_audio(self, elapsed):
        target = elapsed * AUDIO_RATE // SECOND * 4
        if target < self.audio_read - len(self.audio_history):
            return False
        if target > self.audio_read + self.audio.chunks.qsize() * AUDIO_BYTES:
            return False
        while self.audio_read < target:
            if not self.read_audio():
                return False
        offset = target - (self.audio_read - len(self.audio_history))
        self.audio_replay = self.audio_history[offset:]
        return True

    def reuse(self, request):
        original = self.request
        if (self.failed or request.media != original.media or request.end != original.end
                or request.speed_steps != original.speed_steps or not original.start <= request.start < original.end):
            return False
        if request.start == self.position:
            return True
        # An FFmpeg pipe can continue at a new position when the requested samples are already buffered.
        elapsed = ((request.start - original.start) * NORMAL_SPEED_STEPS + original.speed_steps - 1
                   ) // original.speed_steps
        target = elapsed * FPS // SECOND
        if target <= self.frame_index and target not in self.video_history:
            return False
        if target > self.frame_index + self.video.chunks.qsize():
            return False
        if self.audio is not None and not self.seek_audio(elapsed):
            return False
        self.elapsed = elapsed
        self.clock = None
        return True

    def update(self, channel):
        starting = self.clock is None
        if starting and self.audio is not None and not self.audio_paused:
            if len(self.audio_replay) < AUDIO_BYTES and self.audio.chunks.empty() and not self.audio.done.is_set():
                return self.position
        now = monotonic()
        if not starting:
            self.elapsed = round((now - self.clock) * SECOND)
        target = self.elapsed * FPS // SECOND
        while self.frame_index < target:
            frame = self.video.take()
            if frame is None or len(frame) != self.frame_bytes:
                break
            self.frame_index += 1
            self.video_history[self.frame_index] = frame
            if len(self.video_history) > self.history_limit:
                self.video_history.popitem(last=False)
        display = min(target, self.frame_index)
        if display != self.display_index and display in self.video_history:
            self.frame = pygame.image.frombytes(self.video_history[display], self.size, "RGB")
            self.display_index = display
        if starting and self.frame is not None and self.display_index == target:
            self.clock = now - self.elapsed / SECOND
            if self.audio_paused:
                channel.unpause()
                self.audio_paused = False
            elif self.audio is not None:
                samples = self.take_audio()
                if samples:
                    channel.play(pygame.mixer.Sound(buffer=samples))
        if self.audio is not None and self.clock is not None and channel.get_queue() is None:
            samples = self.take_audio()
            if samples:
                channel.queue(pygame.mixer.Sound(buffer=samples))
        return self.position


class Preview:
    def __init__(self, size=SIZE):
        self.size = size
        self.playback = None
        self.prepared = None
        self.planned_playback = None
        self.prepare_after = 0.0
        self.play_start = 0
        self.frame = None
        self.frame_backend = None
        self.stills = OrderedDict()
        self.still_jobs = {}
        self.still = None
        self.still_failed = False
        self.warm_stills = ()
        self.readers = StillReaders()
        self.retired_readers = []
        self.channel = pygame.mixer.Channel(0) if pygame.mixer.get_init() else None

    @property
    def frame_bytes(self):
        return self.size[0] * self.size[1] * 3

    @property
    def cache_limit(self):
        return max(1, min(STILL_CACHE_SIZE, STILL_CACHE_SIZE * FRAME_BYTES // self.frame_bytes))

    @property
    def prediction_limit(self):
        # Leave room for recently viewed frames, especially at larger preview resolutions.
        return min(MAX_PREDICTED_STILLS, self.cache_limit // 2)

    def reset_readers(self):
        self.readers.close()
        self.retired_readers = [pool for pool in self.retired_readers if pool.cleanup.is_alive()]
        self.retired_readers.append(self.readers)
        self.readers = StillReaders()

    def set_size(self, size):
        if size != self.size:
            self.stop(clear=True)
            self.stills.clear()
            self.size = size

    def close(self):
        self.stop()
        self.readers.close(wait=True)
        for pool in self.retired_readers:
            pool.cleanup.join()

    def stop_audio(self):
        if self.channel is not None:
            self.channel.stop()
            # SDL_mixer can promote a queued sound when the current one is stopped.
            self.channel.stop()

    def stop_active(self):
        if self.playback is not None:
            self.playback.stop()
            self.playback = None
            self.stop_audio()

    def discard_prepared(self):
        if self.prepared is not None:
            if self.prepared.audio_paused:
                self.stop_audio()
            self.prepared.stop()
            self.prepared = None

    def suspend_playback(self):
        if self.playback is None:
            return
        self.discard_prepared()
        self.planned_playback = None
        if self.playback.failed:
            self.stop_active()
            return
        self.playback.pause(self.channel)
        self.prepared, self.playback = self.playback, None

    def stop_stills(self):
        for decoder in self.still_jobs.values():
            decoder.stop()
        self.still_jobs.clear()
        self.still = None
        self.warm_stills = ()

    def stop(self, clear=False):
        self.stop_active()
        self.discard_prepared()
        self.planned_playback = None
        self.stop_stills()
        if clear:
            self.frame = None
            self.frame_backend = None
            self.reset_readers()

    def discard(self, paths):
        if self.playback is not None and self.playback.request.media.path in paths:
            self.stop_active()
        if self.prepared is not None and self.prepared.request.media.path in paths:
            self.discard_prepared()
        if self.planned_playback is not None and self.planned_playback.media.path in paths:
            self.planned_playback = None
        if self.still is not None and self.still[0] in paths:
            self.stop(clear=True)
        elif paths:
            for key in tuple(self.still_jobs):
                if key[0] in paths:
                    self.still_jobs.pop(key).stop()
            self.warm_stills = tuple(still for still in self.warm_stills if still[0].path not in paths)
            self.reset_readers()
        for key in tuple(self.stills):
            if key[0] in paths:
                del self.stills[key]

    def show(self, media, position, *, index=None, warm=False, backend=PreviewBackend.PYAV,
             predictions=None):
        self.suspend_playback()
        # A predicted frame may have finished between display updates.
        self.collect_stills()
        target = media, position, index, backend, warm
        key = self.still_key(target)
        self.still = key
        self.still_failed = False
        if predictions is None:
            predictions = self.nearby_stills(media, position, index, warm)
        planned = {}
        for predicted_media, predicted_position, predicted_index in predictions:
            if predicted_index is None:
                continue
            still = predicted_media, predicted_position, predicted_index, backend, warm
            predicted_key = self.still_key(still)
            if predicted_key != key and predicted_key not in planned:
                planned[predicted_key] = still
                if len(planned) >= self.prediction_limit:
                    break
        self.warm_stills = tuple(planned.values()) if self.prediction_limit else ()
        pending = {key}
        if key in self.stills:
            pending.update(planned)
        for obsolete in self.still_jobs.keys() - pending:
            self.still_jobs.pop(obsolete).stop()
        if key in self.stills:
            self.stills.move_to_end(key)
            self.frame, self.frame_backend = self.stills[key]
            self.warm_cache()
        else:
            self.load_still(target)

    def nearby_stills(self, media, position, index, keyframes):
        if index is None:
            return
        points = index.keyframes if keyframes else index.frames
        after = bisect_right(points, position)
        before = bisect_left(points, position) - 1
        for offset in range(self.prediction_limit):
            if after + offset < len(points):
                yield media, points[after + offset], index
            if before - offset >= 0:
                yield media, points[before - offset], index

    @staticmethod
    def still_key(target):
        media, position, index, backend, _ = target
        return media.path, position, index is not None, backend

    def load_still(self, target):
        key = self.still_key(target)
        if key in self.stills or key in self.still_jobs:
            return
        media, position, index, backend, warm = target
        size = self.size
        readers = self.readers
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
                retry = self.still_args(media, earlier, selection, keyframe=False, size=size)
        args = self.still_args(media, start + 2, selection, keyframe=keyframe, size=size)
        decode = None
        rotated = any(data.get("side_data_type") == "Display Matrix"
                      for data in media.video.get("side_data_list", ()))
        if not rotated and (index is not None or position == 0):
            def decode(cancelled):
                if backend is PreviewBackend.MEDIA_FOUNDATION:
                    data = media_foundation_still(media, position, keyframe, index is not None, cancelled,
                                                  start=start, size=size, readers=readers)
                    if data is not None:
                        return data, backend.value
                if av is not None and media.path.suffix.lower() not in TRANSPORT_EXTENSIONS:
                    data = native_still(media, start, position, keyframe, index is not None, cancelled,
                                        size=size, readers=readers, keys_only=keyframe and warm)
                    if data is not None:
                        return data, PreviewBackend.PYAV.value
                return None
        self.still_jobs[key] = Decoder(args, self.frame_bytes, 1, retry, decode=decode)

    @staticmethod
    def still_args(media, start, selection, *, keyframe, size=SIZE):
        seek = ["-ss", seconds(start)] if start > 2 else []
        fast = ["-skip_frame", "nokey"] if keyframe else []
        return [*FFMPEG, "-copyts", "-noaccurate_seek", *seek, *fast,
                "-i", str(media.path), "-map", f"0:{media.video['index']}", "-an", "-sn",
                "-frames:v", "1", "-vf", f"{selection},{video_filter(size)}", "-fps_mode", "passthrough",
                "-threads", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"]

    def warm_cache(self):
        while not self.still_jobs and self.warm_stills:
            still, *remaining = self.warm_stills
            self.warm_stills = tuple(remaining)
            self.load_still(still)

    def collect_stills(self):
        for key, decoder in tuple(self.still_jobs.items()):
            frame = decoder.take()
            if frame is not None and len(frame) == self.frame_bytes:
                self.stills[key] = pygame.image.frombytes(frame, self.size, "RGB"), decoder.backend
                if self.still in self.stills:
                    self.stills.move_to_end(self.still)
                if len(self.stills) > self.cache_limit:
                    self.stills.popitem(last=False)
                del self.still_jobs[key]
                if key == self.still:
                    self.frame, self.frame_backend = self.stills[key]
            elif decoder.done.is_set() and decoder.chunks.empty():
                del self.still_jobs[key]
                if key == self.still:
                    self.still_failed = True

    def update_still(self):
        self.collect_stills()
        if not self.still_failed:
            self.warm_cache()

    def reuse_playback(self, session, request):
        moved = session.position != request.start
        if not session.reuse(request):
            return False
        if moved and (session is self.playback or session.audio_paused):
            self.stop_audio()
            session.audio_paused = False
        return True

    def plan_playback(self, request):
        if request is not None and request == self.planned_playback:
            return
        self.planned_playback = request
        self.prepare_after = monotonic() + PLAYBACK_PREPARE_DELAY
        if self.prepared is not None:
            if request is None or not self.reuse_playback(self.prepared, request):
                self.discard_prepared()

    def prepare_playback(self):
        if self.prepared is None and self.planned_playback is not None:
            self.prepared = PlaybackSession(self.planned_playback, self.size, self.channel is not None)

    def start(self, media, start, length, index=None, *, speed_steps=NORMAL_SPEED_STEPS):
        self.play(PlaybackRequest.create(media, start, length, index, speed_steps))

    def play(self, request):
        self.stop_stills()
        self.planned_playback = None
        if self.playback is None or not self.reuse_playback(self.playback, request):
            self.stop_active()
            if self.prepared is not None and self.reuse_playback(self.prepared, request):
                self.playback, self.prepared = self.prepared, None
            else:
                self.discard_prepared()
                self.playback = PlaybackSession(request, self.size, self.channel is not None)
        self.play_start = request.start
        self.update()

    @property
    def loading(self):
        if self.still is not None:
            return self.still in self.still_jobs
        return self.playback is not None and self.playback.loading

    @property
    def failed(self):
        if self.still is not None:
            return self.still_failed
        return self.playback is not None and self.playback.failed

    def update(self):
        if self.playback is None:
            self.update_still()
            if not self.loading and monotonic() >= self.prepare_after:
                self.prepare_playback()
            return 0
        position = self.playback.update(self.channel)
        if self.playback.frame is not None:
            self.frame = self.playback.frame
            self.frame_backend = "FFmpeg"
        if (self.playback.clock is not None and self.playback.remaining_wall <= NEXT_CLIP_LOOKAHEAD
                and self.playback.buffered):
            self.prepare_playback()
        return max(0, position - self.play_start)

import hashlib
import os
import tempfile
from pathlib import Path
from urllib.parse import quote

import av
import httpx

from meeting_db import DATA_DIR, HOSTED, MAX_AUDIO, MAX_VIDEO


class MediaError(Exception):
    pass


def source_path(meeting):
    return f"{meeting['id']}/source"


def audio_path(meeting):
    return f"{meeting['id']}/audio.mp3"


class MediaStore:
    def __init__(self):
        project = os.getenv("SUPABASE_URL", "").rstrip("/")
        key = os.getenv("SUPABASE_SERVICE_KEY", "")
        self.valid = not (HOSTED or project or key) or bool(project.startswith("https://") and key)
        self.base = f"{project}/storage/v1" if project else ""
        self.bucket = "meeting-media"
        self.headers = {"apikey": key}
        if key and not key.startswith("sb_secret_"):
            self.headers["Authorization"] = f"Bearer {key}"
        self.folder = DATA_DIR / "media"

    def validate(self):
        if not self.valid:
            raise RuntimeError("SUPABASE_URL and SUPABASE_SERVICE_KEY are required")

    @property
    def cloud(self):
        return bool(self.base)

    def object_url(self, action, path):
        return f"{self.base}/object/{action}{self.bucket}/{quote(path, safe='/')}"

    def signed_upload(self, path):
        if not self.cloud:
            return f"/api/uploads/{path.split('/')[0]}/file"
        response = httpx.post(self.object_url("upload/sign/", path), headers=self.headers,
                              json={}, timeout=15)
        response.raise_for_status()
        return f"{self.base}/{response.json()['url'].lstrip('/')}"

    def signed_audio(self, path):
        if not self.cloud:
            return f"/api/meetings/{path.split('/')[0]}/audio/file"
        response = httpx.post(self.object_url("sign/", path), headers=self.headers,
                              json={"expiresIn": 600}, timeout=15)
        response.raise_for_status()
        return f"{self.base}/{response.json()['signedURL'].lstrip('/')}"

    def size(self, path):
        if not self.cloud:
            try:
                return (self.folder / path).stat().st_size
            except FileNotFoundError:
                return None
        response = httpx.head(self.object_url("authenticated/", path), headers=self.headers, timeout=15)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return int(response.headers["content-length"])

    def download(self, path, destination, maximum):
        if not self.cloud:
            with (self.folder / path).open("rb") as media:
                return write_stream(destination, iter(lambda: media.read(262144), b""), maximum)
        with httpx.stream("GET", self.object_url("authenticated/", path), headers=self.headers,
                          timeout=30) as response:
            response.raise_for_status()
            return write_stream(destination, response.iter_bytes(262144), maximum)

    def put(self, path, data, content_type, replace=False):
        if self.cloud:
            headers = {**self.headers, "Content-Type": content_type, "x-upsert": str(replace).lower()}
            httpx.post(self.object_url("", path), headers=headers, content=data, timeout=30).raise_for_status()
            return
        location = self.folder / path
        location.parent.mkdir(parents=True, exist_ok=True)
        if replace:
            with tempfile.NamedTemporaryFile(dir=location.parent, delete=False) as handle:
                temp = Path(handle.name)
                handle.write(data)
            try:
                temp.replace(location)
            finally:
                temp.unlink(missing_ok=True)
        else:
            with location.open("xb") as handle:
                handle.write(data)

    def delete(self, path):
        self.delete_many([path])

    def delete_many(self, paths):
        if not paths:
            return
        if self.cloud:
            httpx.request("DELETE", f"{self.base}/object/{self.bucket}", headers=self.headers,
                          json={"prefixes": paths}, timeout=15).raise_for_status()
            return
        for path in paths:
            location = self.folder / path
            location.unlink(missing_ok=True)
            try:
                location.parent.rmdir()
            except OSError:
                pass


def write_stream(destination, chunks, maximum):
    digest = hashlib.sha256()
    size = 0
    with destination.open("wb") as target:
        for chunk in chunks:
            size += len(chunk)
            if size > maximum:
                raise MediaError("Размер файла превышает допустимый предел.")
            digest.update(chunk)
            target.write(chunk)
    if not size:
        raise MediaError("Файл пуст.")
    return digest.hexdigest()


def extract_audio(source, target, kind, extension):
    """Validate a downloaded video or a browser-extracted track and normalize it."""
    try:
        with av.open(str(source), mode="r") as container:
            formats = set(container.format.name.split(","))
            if kind == "video":
                with source.open("rb") as handle:
                    header = handle.read(4096)
                mp4 = extension == ".mp4" and "mp4" in formats and header[4:8] == b"ftyp"
                webm = (extension == ".webm" and "webm" in formats and
                        header.startswith(bytes.fromhex("1a45dfa3")) and b"\x42\x82\x84webm" in header)
                video_streams = [stream for stream in container.streams.video
                                 if not stream.disposition & type(stream.disposition).attached_pic]
                if not (mp4 or webm) or not video_streams:
                    raise MediaError("Нужен корректный видеофайл MP4 или WebM.")
            elif "mp3" not in formats or container.streams.video:
                raise MediaError("Некорректная аудиодорожка из браузера.")

            if not container.streams.audio:
                raise MediaError("В записи нет аудиодорожки.")
            stream = container.streams.audio[0]
            duration = (container.duration or 0) / av.time_base
            duration_limit = 300 if kind == "video" else 300.05
            if duration > duration_limit:
                raise MediaError("Длительность записи превышает 5 минут.")
            if kind == "video" and not duration:
                duration = duration_from_packets(container)
                container.seek(0, backward=True)
            if duration > duration_limit:
                raise MediaError("Длительность записи превышает 5 минут.")

            samples = 0
            peak = 0
            resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
            with av.open(str(target), mode="w", format="mp3") as output:
                encoder = output.add_stream("libmp3lame", rate=16000)
                encoder.layout = "mono"
                encoder.bit_rate = 64000
                for frame in container.decode(stream):
                    for audio in resampler.resample(frame):
                        audio.pts = None
                        samples += audio.samples
                        if peak <= 2:
                            plane = memoryview(bytes(audio.planes[0])).cast("h")[:audio.samples]
                            peak = max(peak, abs(min(plane)), abs(max(plane))) if len(plane) else peak
                        if samples > 4_800_800:
                            raise MediaError("Длительность записи превышает 5 минут.")
                        output.mux(encoder.encode(audio))
                for audio in resampler.resample(None):
                    audio.pts = None
                    samples += audio.samples
                    output.mux(encoder.encode(audio))
                output.mux(encoder.encode(None))
    except (av.error.FFmpegError, ValueError, OverflowError) as exc:
        raise MediaError("Видео или аудиодорожка повреждены либо кодек не поддерживается.") from exc

    if not samples or not target.exists() or target.stat().st_size > MAX_AUDIO:
        raise MediaError("Не удалось получить аудиодорожку допустимого размера.")
    return max(duration, samples / 16000), peak <= 2


def duration_from_packets(container):
    beginning = None
    ending = 0.0
    for packet in container.demux():
        if packet.pts is None or packet.time_base is None:
            continue
        start = float(packet.pts * packet.time_base)
        end = start + float((packet.duration or 0) * packet.time_base)
        beginning = start if beginning is None else min(beginning, start)
        ending = max(ending, end)
        if ending - beginning > 300:
            raise MediaError("Длительность записи превышает 5 минут.")
    return ending - beginning if beginning is not None else 0


def prepare_media(store, meeting):
    """Process a trusted storage object regardless of how it arrived there."""
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "source"
        target = Path(directory) / "audio.mp3"
        kind = meeting["source_kind"]
        allowed = MAX_VIDEO if kind == "video" else MAX_AUDIO
        digest = store.download(source_path(meeting), source, allowed)
        if kind == "video" and digest != meeting["digest"]:
            raise MediaError("Загруженный файл отличается от выбранного.")
        duration, silent = extract_audio(source, target, kind, Path(meeting["filename"]).suffix.lower())
        data = target.read_bytes()
        store.put(audio_path(meeting), data, "audio/mpeg", replace=True)
        return duration, len(data), silent

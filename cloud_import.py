import hashlib
import re
import time
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import httpx

from meeting_db import MAX_VIDEO
from meeting_media import MediaError


def cloud_url(value):
    """Only platform-owned HTTPS endpoints, also for every redirect."""
    try:
        if "\\" in value or any(ord(char) < 33 for char in value):
            raise ValueError
        url = urlsplit(value)
        host = url.hostname or ""
        if url.scheme != "https" or url.netloc.lower() != host or not re.fullmatch(r"[a-z0-9.-]+", host):
            raise ValueError
    except ValueError:
        raise MediaError("Нужна прямая HTTPS-ссылка на видео без логина и пароля.") from None
    if host in {"disk.yandex.ru", "disk.yandex.com", "yadi.sk", "disk.yandex.kz", "disk.yandex.by"} and url.path.startswith(("/i/", "/d/")):
        return urlunsplit(("https", host, url.path, url.query, ""))
    if host in {"www.dropbox.com", "dropbox.com"}:
        if not url.path.startswith(("/s/", "/scl/fi/")):
            raise MediaError("Выберите отдельный файл Dropbox и откройте доступ по ссылке.")
        query = [p for p in url.query.split("&") if p and p.split("=")[0] not in {"raw", "dl"}]
        return urlunsplit(("https", host, url.path, "&".join(query + ["dl=1"]), ""))
    if not (host in {"storage.googleapis.com", "mds.storage.yandex.net"} or (host.endswith(".supabase.co") and url.path.startswith("/storage/v1/object/"))
            or host.endswith((".dropboxusercontent.com",
            ".storage.googleapis.com", ".blob.core.windows.net", ".disk.yandex.ru", ".disk.yandex.net"))
            or re.fullmatch(r"(?:[a-z0-9.-]+\.)?s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com", host)):
        raise MediaError("Нужна ссылка на скачивание из Dropbox, Google Cloud Storage, S3, Supabase Storage, Azure Blob или Яндекс Диска.")
    return urlunsplit(("https", host, url.path, url.query, ""))


def fetch_video(value):
    url = cloud_url(value.strip())
    deadline = time.monotonic() + 90
    try:
        with httpx.Client(timeout=15, trust_env=False, follow_redirects=False) as client:
            link = urlsplit(url)
            if link.hostname in {"disk.yandex.ru", "disk.yandex.com", "yadi.sk", "disk.yandex.kz", "disk.yandex.by"}:
                result = client.get("https://cloud-api.yandex.net/v1/disk/public/resources/download",
                                    params={"public_key": url})
                if result.status_code != 200:
                    raise MediaError(f"Яндекс Диск не выдал файл (HTTP {result.status_code}). Проверьте доступ и разрешение на скачивание.")
                url = cloud_url(result.json().get("href") or "")
            for _ in range(6):
                client.cookies.clear()
                with client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response:
                    if response.is_redirect and response.headers.get("location"):
                        url = cloud_url(urljoin(url, response.headers["location"]))
                        continue
                    if response.status_code in (401, 403, 404, 410, 429):
                        raise MediaError({
                            401: "Облако требует входа.", 403: "Доступ закрыт или ссылка истекла.",
                            404: "Файл не найден.", 410: "Срок действия ссылки истёк.",
                            429: "Облако ограничило частоту скачиваний.",
                        }[response.status_code])
                    if response.status_code != 200:
                        raise MediaError(f"Облако отклонило скачивание (HTTP {response.status_code}).")
                    if "text/html" in response.headers.get("content-type", "").lower():
                        raise MediaError("Ссылка открывает веб-страницу. Нужен доступ к самому видео.")
                    length = response.headers.get("content-length")
                    if length and int(length) > MAX_VIDEO:
                        raise MediaError("Видео превышает 50 МБ.")
                    data = bytearray()
                    for chunk in response.iter_raw(131072):
                        if time.monotonic() > deadline:
                            raise MediaError("Время скачивания истекло.")
                        if len(data) + len(chunk) > MAX_VIDEO:
                            raise MediaError("Видео превышает 50 МБ.")
                        data.extend(chunk)
                    if not data:
                        raise MediaError("Облако вернуло пустой файл.")
                    if data[4:8] == b"ftyp":
                        ext = ".mp4"
                    elif data.startswith(bytes.fromhex("1a45dfa3")) and b"\x42\x82\x84webm" in data[:4096]:
                        ext = ".webm"
                    else:
                        raise MediaError("По ссылке нет видео MP4 или WebM.")
                    name = unquote(urlsplit(value).path).split("/")[-1]
                    name = re.sub(r"[\x00-\x1f\\]", "", name)
                    if not name.lower().endswith(ext) or len(name) > 200:
                        name = "Видеовстреча" + ext
                    return name, hashlib.sha256(data).hexdigest(), bytes(data)
    except httpx.TimeoutException:
        raise MediaError("Облако не ответило вовремя.") from None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        raise MediaError("Не удалось скачать файл. Проверьте ссылку и доступ к ней.") from None
    raise MediaError("Слишком много перенаправлений при скачивании.")


#!/usr/bin/env python3
"""Скачивание одного или нескольких плейлистов Яндекс Музыки по ссылке.

Токен берётся из --token, переменной YANDEX_MUSIC_TOKEN / YANDEX_TOKEN
или файла .env / token.txt. Если токена нет, его можно получить через --login.
К API ходим редко: метаданные треков запрашиваются пачками, файлы качаются
по одному с большой паузой и длинным таймаутом.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence
from urllib.parse import urlparse

from yandex_music import Client, Playlist, Track
from yandex_music.exceptions import (
    NetworkError,
    NotFoundError,
    TimedOutError,
    UnauthorizedError,
    YandexMusicError,
)
from yandex_music.utils.request import Request

YANDEX_HOST_RE = re.compile(r"(^|\.)music\.yandex\.(ru|com|kz|by|uz)$", re.IGNORECASE)
UUID_BODY = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
PLAYLIST_UUID = rf"(?:[a-z]{{2}}\.)?{UUID_BODY}"
USER_PLAYLIST_RE = re.compile(
    rf"/users/([^/]+)/playlists/(\d+|{PLAYLIST_UUID})",
    re.IGNORECASE,
)
UUID_PLAYLIST_RE = re.compile(rf"/playlists/({PLAYLIST_UUID})", re.IGNORECASE)
IFRAME_PLAYLIST_RE = re.compile(r"/iframe/playlist/([^/]+)/(\d+)", re.IGNORECASE)
UID_KIND_RE = re.compile(r"^(\d+):(\d+)$")
BARE_UUID_RE = re.compile(rf"^{PLAYLIST_UUID}$", re.IGNORECASE)
UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
TOKEN_FILES = (".env", "token.txt")
TOKEN_ENV_NAMES = ("YANDEX_MUSIC_TOKEN", "YANDEX_TOKEN")
TOKEN_FILE_KEYS = ("YANDEX_MUSIC_TOKEN", "YANDEX_TOKEN")
PROXY_ENV_NAMES = ("YANDEX_MUSIC_PROXY", "HTTPS_PROXY", "https_proxy")
GEO_BLOCK_MARKERS = ("451", "Unavailable For Legal Reasons")

DEFAULT_TIMEOUT = 120.0
DEFAULT_DELAY = 5.0
DEFAULT_PAGE_SIZE = 100
DEFAULT_OUTPUT = "downloads"
AUDIO_SUFFIXES = {".aac", ".flac", ".m4a", ".mp3", ".ogg", ".opus", ".wav", ".weba", ".webm"}
TRACK_NUMBER_PREFIX_RE = re.compile(r"^\d+[\.\)\-_ ]+")

QUALITY_FALLBACK = {
    "flac": (
        ("lossless", ["flac", "flac-mp4"]),
        ("hq", ["mp3"]),
        ("nq", ["mp3"]),
    ),
    "high": (
        ("hq", ["mp3"]),
        ("nq", ["mp3"]),
    ),
    "mid": (("nq", ["mp3"]),),
}


@dataclass(frozen=True)
class PlaylistRef:
    raw: str
    key: str
    uuid: Optional[str] = None
    user: Optional[str] = None
    kind: Optional[int] = None


def parse_playlist_ref(value: str) -> PlaylistRef:
    value = value.strip()
    uid_kind = UID_KIND_RE.fullmatch(value)
    if uid_kind:
        user, kind = uid_kind.group(1), int(uid_kind.group(2))
        return PlaylistRef(raw=value, key=f"{user}:{kind}", user=user, kind=kind)

    parsed = urlparse(value)
    host = (parsed.netloc or "").lower()
    path = parsed.path or value
    if host and not YANDEX_HOST_RE.search(host.split(":")[0]):
        raise ValueError(f"Ожидалась ссылка на music.yandex.ru, получено: {value}")

    user_match = USER_PLAYLIST_RE.search(path)
    if user_match:
        user, kind_raw = user_match.group(1), user_match.group(2)
        if kind_raw.isdigit():
            kind = int(kind_raw)
            return PlaylistRef(raw=value, key=f"{user}:{kind}", user=user, kind=kind)
        return PlaylistRef(raw=value, key=kind_raw.lower(), uuid=kind_raw)

    iframe_match = IFRAME_PLAYLIST_RE.search(path)
    if iframe_match:
        user, kind = iframe_match.group(1), int(iframe_match.group(2))
        return PlaylistRef(raw=value, key=f"{user}:{kind}", user=user, kind=kind)

    uuid_match = UUID_PLAYLIST_RE.search(path)
    if uuid_match:
        uuid = uuid_match.group(1)
        return PlaylistRef(raw=value, key=uuid.lower(), uuid=uuid)

    if BARE_UUID_RE.fullmatch(value):
        return PlaylistRef(raw=value, key=value.lower(), uuid=value)

    raise ValueError(
        "Не удалось разобрать ссылку на плейлист. Примеры:\n"
        "  https://music.yandex.ru/users/yamusic-bestsongs/playlists/42650\n"
        "  https://music.yandex.ru/playlists/lk.12345678-1234-1234-1234-123456789abc"
    )


def parse_quality(value: str) -> str:
    mapping = {
        "mid": "mid",
        "nq": "mid",
        "192": "mid",
        "high": "high",
        "hq": "high",
        "320": "high",
        "flac": "flac",
        "lossless": "flac",
    }
    key = value.strip().lower()
    if key not in mapping:
        raise argparse.ArgumentTypeError("Качество: mid, high или flac")
    return mapping[key]


def load_token_from_files(root: Path) -> Optional[str]:
    for name in TOKEN_FILES:
        path = root / name
        if not path.is_file():
            continue
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            upper = line.upper()
            for key in TOKEN_FILE_KEYS:
                prefix = f"{key}="
                if upper.startswith(prefix):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
            if name == "token.txt":
                return line
    return None


def env_token() -> str:
    for name in TOKEN_ENV_NAMES:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


def resolve_proxy(cli_proxy: Optional[str]) -> Optional[str]:
    if cli_proxy and cli_proxy.strip():
        return cli_proxy.strip()
    for name in PROXY_ENV_NAMES:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return None


def is_geo_block(exc: BaseException) -> bool:
    text = str(exc)
    return any(marker in text for marker in GEO_BLOCK_MARKERS)


def geo_block_exit() -> None:
    raise SystemExit(
        "Яндекс Музыка ответила 451: сервис недоступен с этого IP.\n"
        "Запускайте скрипт из России или СНГ либо передайте прокси:\n"
        "  --proxy http://host:port\n"
        "Прокси также можно задать через YANDEX_MUSIC_PROXY или HTTPS_PROXY."
    )


def save_token(token: str, root: Path) -> Path:
    path = root / "token.txt"
    path.write_text(token.strip() + "\n", encoding="utf-8")
    return path


def login_and_save_token(timeout: float, proxy: Optional[str] = None) -> str:
    client = Client(request=Request(timeout=timeout, proxy_url=proxy))

    def on_code(code) -> None:
        print("Откройте ссылку и подтвердите вход:")
        print(f"  {code.verification_url}")
        print(f"Код: {code.user_code}")

    print("Запрашиваю код входа в Яндекс...")
    oauth = client.device_auth(on_code=on_code)
    token = (oauth.access_token or "").strip()
    if not token:
        raise SystemExit("Яндекс не вернул токен.")
    path = save_token(token, Path.cwd())
    print(f"Токен сохранён в {path}")
    return token


def resolve_token(cli_token: Optional[str], login: bool, timeout: float, proxy: Optional[str] = None) -> str:
    token = (cli_token or env_token() or load_token_from_files(Path.cwd()) or "").strip()
    if token:
        return token
    if login:
        return login_and_save_token(timeout, proxy)
    raise SystemExit(
        "Нет токена Яндекс Музыки.\n"
        "Как получить:\n"
        "  1. python main.py --login\n"
        "     или откройте https://oauth.yandex.ru/authorize?response_type=token"
        "&client_id=23cabbbdc6cd418abb4b39c32c41195d\n"
        "  2. Скопируйте access_token из адреса после входа.\n"
        "Передайте его через --token, переменную YANDEX_MUSIC_TOKEN "
        "или файл .env / token.txt."
    )


def sanitize_filename(name: str, max_len: int = 120) -> str:
    name = UNSAFE_FILENAME_RE.sub("_", name).strip(" .")
    name = re.sub(r"\s+", " ", name)
    if not name:
        name = "track"
    return name[:max_len]


def extension_for(codec: str) -> str:
    lowered = (codec or "").lower()
    if lowered == "flac":
        return ".flac"
    if lowered.endswith("-mp4") or lowered in {"aac", "he-aac"}:
        return ".m4a"
    return ".mp3"


def track_label(track: Track) -> str:
    artists = ", ".join(track.artists_name() or [])
    title = track.title or str(track.id)
    version = (track.version or "").strip()
    if version and version.lower() not in title.lower():
        title = f"{title} ({version})"
    if artists:
        return f"{artists} - {title}"
    return title


def playlist_key(playlist: Playlist, fallback: str) -> str:
    if playlist.playlist_uuid:
        return str(playlist.playlist_uuid)
    owner = None
    if playlist.owner is not None:
        owner = playlist.owner.login or playlist.owner.uid
    if owner and playlist.kind is not None:
        return f"{owner}:{playlist.kind}"
    return fallback


def build_client(token: str, timeout: float, proxy: Optional[str] = None) -> Client:
    client = Client(token, request=Request(timeout=timeout, proxy_url=proxy)).init()
    account = getattr(getattr(client, "me", None), "account", None)
    if account is not None and getattr(account, "service_available", True) is False:
        print("Яндекс Музыка пометила сервис как недоступный для этого IP.")
        if not proxy:
            print("Если дальше будет ошибка 451, запустите скрипт из России/СНГ или укажите --proxy.")
    return client


def sleep_after_error(seconds: float, reason: str) -> None:
    print(f"  пауза {seconds:.0f} с ({reason})")
    time.sleep(seconds)


def with_retries(action, *, attempts: int = 3, wait: float = 45.0):
    last_error: Optional[BaseException] = None
    for attempt in range(1, attempts + 1):
        try:
            return action()
        except UnauthorizedError:
            raise
        except TimedOutError as exc:
            last_error = exc
            if attempt == attempts:
                break
            sleep_after_error(wait, f"таймаут, попытка {attempt}/{attempts}")
        except NetworkError as exc:
            if is_geo_block(exc):
                raise
            last_error = exc
            if attempt == attempts:
                break
            sleep_after_error(wait, f"сеть, попытка {attempt}/{attempts}")
    assert last_error is not None
    raise last_error


def fetch_playlist(client: Client, ref: PlaylistRef) -> Optional[Playlist]:
    if ref.uuid:
        return with_retries(lambda: client.playlist(ref.uuid))
    return with_retries(lambda: client.users_playlists(ref.kind, ref.user))


def fetch_full_tracks(client: Client, playlist: Playlist, page_size: int, delay: float) -> List[Track]:
    shorts = list(playlist.tracks or [])
    expected = playlist.track_count or 0
    if (not shorts or (expected and len(shorts) < expected)) and playlist.kind is not None:
        owner = None
        if playlist.owner is not None:
            owner = playlist.owner.uid or playlist.owner.login
        refreshed = with_retries(lambda: client.users_playlists(playlist.kind, owner))
        if refreshed is not None:
            shorts = list(refreshed.tracks or [])
            playlist = refreshed
    if (not shorts or (expected and len(shorts) < expected)) and playlist.playlist_uuid:
        refreshed = with_retries(lambda: client.playlist(playlist.playlist_uuid))
        if refreshed is not None:
            shorts = list(refreshed.tracks or [])
            playlist = refreshed

    ready: List[Optional[Track]] = []
    pending_ids: List[str] = []
    pending_indexes: List[int] = []
    for index, short in enumerate(shorts):
        if short.track is not None:
            ready.append(short.track)
            continue
        ready.append(None)
        pending_ids.append(short.track_id)
        pending_indexes.append(index)

    fetched: List[Track] = []
    for offset in range(0, len(pending_ids), page_size):
        chunk = pending_ids[offset : offset + page_size]
        page = with_retries(lambda ids=chunk: client.tracks(ids))
        fetched.extend(page or [])
        if offset + page_size < len(pending_ids):
            time.sleep(delay)

    by_id = {}
    for track in fetched:
        by_id[str(track.id)] = track
        by_id[track.track_id] = track

    tracks: List[Track] = []
    fetched_iter = iter(fetched)
    for index, current in enumerate(ready):
        if current is not None:
            tracks.append(current)
            continue
        short = shorts[index]
        track = by_id.get(short.track_id) or by_id.get(str(short.id))
        if track is None:
            track = next(fetched_iter, None)
        if track is not None:
            tracks.append(track)
    return tracks


def pick_file_info(client: Client, track: Track, quality: str):
    last_error: Optional[BaseException] = None
    track_id = track.track_id if hasattr(track, "track_id") else track.id
    for api_quality, codecs in QUALITY_FALLBACK[quality]:
        try:
            info = with_retries(
                lambda q=api_quality, c=codecs: track.get_file_info(
                    quality=q, codecs=c, transport="raw"
                )
            )
        except UnauthorizedError:
            raise
        except (TimedOutError, NetworkError, YandexMusicError) as exc:
            last_error = exc
            continue
        if info and info.download_info:
            return info
    if last_error:
        raise last_error
    # На случай, если короткий метод модели недоступен.
    for api_quality, codecs in QUALITY_FALLBACK[quality]:
        info = with_retries(
            lambda q=api_quality, c=codecs: client.tracks_file_info(
                track_id, quality=q, codecs=c, transport="raw"
            )
        )
        if info and info.download_info:
            return info
    return None


def download_file(info, destination: Path, timeout: float) -> None:
    tmp_path = destination.with_suffix(destination.suffix + ".part")
    if tmp_path.exists():
        tmp_path.unlink()
    with_retries(lambda: info.download_info.download(str(tmp_path), timeout=timeout))
    tmp_path.replace(destination)


def is_usable_audio(path: Path) -> bool:
    if not path.is_file() or path.suffix.lower() not in AUDIO_SUFFIXES:
        return False
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def normalized_stem(stem: str) -> str:
    return sanitize_filename(TRACK_NUMBER_PREFIX_RE.sub("", stem)).casefold()


def stem_matches_label(stem: str, label: str) -> bool:
    suffix_label = sanitize_filename(label)
    if stem == suffix_label or stem.endswith(label) or stem.endswith(suffix_label):
        return True
    return normalized_stem(stem) == normalized_stem(label)


def find_existing(target_dir: Path, label: str) -> Optional[Path]:
    for path in target_dir.glob("*"):
        if is_usable_audio(path) and stem_matches_label(path.stem, label):
            return path
    return None


def resolve_extra_sources(paths: Optional[Sequence[Path]]) -> List[Path]:
    resolved: List[Path] = []
    for raw in paths or []:
        folder = raw.expanduser()
        if not folder.is_dir():
            raise SystemExit(f"Папка --extra-sources не найдена: {folder}")
        resolved.append(folder)
    return resolved


def collect_extra_source_files(sources: Sequence[Path]) -> List[Path]:
    files: List[Path] = []
    seen = set()
    for source in sources:
        for path in source.rglob("*"):
            if not is_usable_audio(path):
                continue
            key = path.resolve()
            if key in seen:
                continue
            seen.add(key)
            files.append(path)
    return files


def find_extra_source(files: Sequence[Path], label: str) -> Optional[Path]:
    for path in files:
        if stem_matches_label(path.stem, label):
            return path
    return None


def copy_local_track(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.resolve() == destination.resolve():
        return
    shutil.copy2(source, destination)


@dataclass
class PlaylistResult:
    playlist_id: str
    title: str
    ok: int = 0
    copied: int = 0
    skipped: int = 0
    failed: int = 0
    error: Optional[str] = None


def unique_playlist_refs(refs: Sequence[str]) -> List[str]:
    seen = set()
    unique: List[str] = []
    for ref in refs:
        parsed = parse_playlist_ref(ref)
        if parsed.key in seen:
            print(f"Пропускаю повтор: {ref}")
            continue
        seen.add(parsed.key)
        unique.append(ref)
    return unique


def download_playlist(
    client: Client,
    playlist_ref: str,
    output_dir: Path,
    quality: str,
    timeout: float,
    delay: float,
    page_size: int,
    skip_existing: bool,
    numerate_songs: bool = False,
    extra_files: Optional[Sequence[Path]] = None,
) -> PlaylistResult:
    ref = parse_playlist_ref(playlist_ref)
    result = PlaylistResult(playlist_id=ref.key, title=ref.key)

    print(f"Плейлист {ref.key}: запрашиваю метаданные...")
    try:
        playlist = fetch_playlist(client, ref)
    except NotFoundError:
        playlist = None
    except NetworkError as exc:
        if is_geo_block(exc):
            geo_block_exit()
        raise
    if playlist is None:
        result.error = "не найден"
        print(f"  плейлист {ref.key} не найден, пропускаю")
        return result

    result.playlist_id = playlist_key(playlist, ref.key)
    result.title = playlist.title or result.playlist_id
    folder_name = sanitize_filename(result.title or f"playlist_{result.playlist_id}")
    target_dir = output_dir / folder_name
    target_dir.mkdir(parents=True, exist_ok=True)

    time.sleep(delay)
    tracks = fetch_full_tracks(client, playlist, page_size, delay)
    if not tracks:
        result.error = "нет треков"
        print("  в плейлисте нет треков, пропускаю")
        return result

    print(f"{result.title}: {len(tracks)} треков → {target_dir}")
    width = max(2, len(str(len(tracks))))
    extra_files = extra_files or []

    for index, track in enumerate(tracks, start=1):
        prefix = f"{index:0{width}d}"
        label = track_label(track)
        print(f"[{prefix}/{len(tracks)}] {label}")

        existing = find_existing(target_dir, label)
        if skip_existing and existing is not None:
            print(f"  уже есть: {existing.name}")
            result.skipped += 1
            continue

        local_copy = None if existing is not None else find_extra_source(extra_files, label)
        if local_copy is not None:
            filename = sanitize_filename(f"{prefix}. {label}" if numerate_songs else label) + local_copy.suffix.lower()
            destination = target_dir / filename
            try:
                copy_local_track(local_copy, destination)
            except Exception as exc:
                print(f"  ошибка копирования: {exc}")
                result.failed += 1
                continue
            print(f"  скопировано из {local_copy}: {destination.name}")
            result.copied += 1
            continue

        if track.available is False:
            print("  трек недоступен в этом регионе или аккаунте")
            result.failed += 1
            continue

        try:
            info = pick_file_info(client, track, quality)
        except UnauthorizedError:
            raise SystemExit("Токен отклонён. Проверьте YANDEX_MUSIC_TOKEN и подписку.")
        except Exception as exc:
            print(f"  не удалось получить файл: {exc}")
            result.failed += 1
            time.sleep(delay)
            continue

        if info is None or info.download_info is None:
            print("  нет файла для скачивания (нужна подписка или трек недоступен)")
            result.failed += 1
            time.sleep(delay)
            continue

        codec = info.download_info.codec or ""
        filename = sanitize_filename(f"{prefix}. {label}" if numerate_songs else label) + extension_for(codec)
        destination = target_dir / filename
        if destination.exists() and not skip_existing:
            destination.unlink()
        time.sleep(delay)
        try:
            download_file(info, destination, timeout)
        except Exception as exc:
            print(f"  ошибка скачивания: {exc}")
            result.failed += 1
            time.sleep(delay)
            continue

        bitrate = info.download_info.bitrate
        quality_note = codec if not bitrate else f"{codec} {bitrate} kbps"
        print(f"  сохранено ({quality_note}): {destination.name}")
        result.ok += 1
        time.sleep(delay)

    print(
        f"Плейлист «{result.title}»: скачано {result.ok}, "
        f"скопировано {result.copied}, пропущено {result.skipped}, ошибок {result.failed}"
    )
    return result


def download_playlists(
    playlist_refs: Sequence[str],
    token: str,
    output_dir: Path,
    quality: str,
    timeout: float,
    delay: float,
    page_size: int,
    skip_existing: bool,
    numerate_songs: bool = False,
    proxy: Optional[str] = None,
    extra_sources: Optional[Sequence[Path]] = None,
) -> List[PlaylistResult]:
    refs = unique_playlist_refs(playlist_refs)
    extra_dirs = resolve_extra_sources(extra_sources)
    extra_files = collect_extra_source_files(extra_dirs)
    if extra_dirs:
        print(f"Дополнительные источники: {len(extra_files)} непустых аудиофайлов")
    try:
        client = build_client(token, timeout, proxy)
    except NetworkError as exc:
        if is_geo_block(exc):
            geo_block_exit()
        raise
    results: List[PlaylistResult] = []

    for index, playlist_ref in enumerate(refs, start=1):
        print(f"\n=== Плейлист {index}/{len(refs)}: {playlist_ref} ===")
        try:
            result = download_playlist(
                client=client,
                playlist_ref=playlist_ref,
                output_dir=output_dir,
                quality=quality,
                timeout=timeout,
                delay=delay,
                page_size=page_size,
                skip_existing=skip_existing,
                numerate_songs=numerate_songs,
                extra_files=extra_files,
            )
        except UnauthorizedError:
            raise
        except NetworkError as exc:
            if is_geo_block(exc):
                geo_block_exit()
            parsed = parse_playlist_ref(playlist_ref)
            result = PlaylistResult(
                playlist_id=parsed.key,
                title=parsed.key,
                error=str(exc),
            )
            print(f"  ошибка плейлиста {parsed.key}: {exc}")
        except Exception as exc:
            parsed = parse_playlist_ref(playlist_ref)
            result = PlaylistResult(
                playlist_id=parsed.key,
                title=parsed.key,
                error=str(exc),
            )
            print(f"  ошибка плейлиста {parsed.key}: {exc}")
        results.append(result)
        if index < len(refs):
            time.sleep(delay)

    print("\n=== Итого ===")
    for result in results:
        status = result.error or (
            f"скачано {result.ok}, скопировано {result.copied}, "
            f"пропущено {result.skipped}, ошибок {result.failed}"
        )
        print(f"{result.title} ({result.playlist_id}): {status}")
    return results


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Скачать один или несколько плейлистов с Яндекс Музыки (мало запросов, длинные паузы)."
    )
    parser.add_argument(
        "playlists",
        nargs="*",
        metavar="PLAYLIST",
        help="Ссылка на плейлист; можно указать несколько через пробел",
    )
    parser.add_argument("--token", help="Токен авторизации (иначе YANDEX_MUSIC_TOKEN / .env / token.txt)")
    parser.add_argument(
        "--login",
        action="store_true",
        help="Получить токен через вход по коду и сохранить его в token.txt",
    )
    parser.add_argument(
        "--proxy",
        help="Прокси для запросов к Яндексу (иначе YANDEX_MUSIC_PROXY / HTTPS_PROXY)",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path(DEFAULT_OUTPUT),
        help=f"Каталог для сохранения (по умолчанию {DEFAULT_OUTPUT})",
    )
    parser.add_argument(
        "-q",
        "--quality",
        type=parse_quality,
        default="high",
        help="mid (nq), high (hq) или flac (lossless)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f"Таймаут HTTP в секундах (по умолчанию {DEFAULT_TIMEOUT:.0f})",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        help=f"Пауза между запросами/треками в секундах (по умолчанию {DEFAULT_DELAY:.0f})",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=DEFAULT_PAGE_SIZE,
        help=f"Сколько треков брать за один запрос метаданных (по умолчанию {DEFAULT_PAGE_SIZE})",
    )
    parser.add_argument(
        "--numerate-songs",
        action="store_true",
        help="Добавлять ли номер песни в начало её названия",
    )
    parser.add_argument(
        "--no-skip-existing",
        action="store_true",
        help="Качать заново даже если файл уже есть",
    )
    parser.add_argument(
        "--extra-sources",
        action="append",
        type=Path,
        default=[],
        metavar="DIR",
        help="Папка с уже имеющимися песнями; флаг можно указать несколько раз",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    proxy = resolve_proxy(args.proxy)
    if args.login and not args.playlists:
        login_and_save_token(args.timeout, proxy)
        return
    if not args.playlists:
        raise SystemExit("Укажите ссылку на плейлист или запустите с --login.")
    token = resolve_token(args.token, args.login, args.timeout, proxy)
    try:
        download_playlists(
            playlist_refs=args.playlists,
            token=token,
            output_dir=args.output,
            quality=args.quality,
            timeout=args.timeout,
            delay=args.delay,
            page_size=max(1, args.page_size),
            skip_existing=not args.no_skip_existing,
            numerate_songs=args.numerate_songs,
            proxy=proxy,
            extra_sources=args.extra_sources,
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    except UnauthorizedError as exc:
        raise SystemExit("Токен отклонён. Проверьте YANDEX_MUSIC_TOKEN и подписку.") from exc
    except NetworkError as exc:
        if is_geo_block(exc):
            geo_block_exit()
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    main()

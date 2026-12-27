# yandex-music-playlist-downloader

Скачивает плейлисты с [Яндекс Музыки](https://music.yandex.ru) по ссылке. Треки качаются по одному, с длинным таймаутом и паузой между запросами.

Нужен аккаунт Яндекса. Для качества `high` (обычно 320 kbps) и `flac` нужна подписка Плюс.

Яндекс Музыка отвечает с IP из России и СНГ. Если API возвращает ошибку 451, запустите скрипт из этого региона или передайте `--proxy`.

## Установка

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

На Windows активация: `.venv\Scripts\activate`.

## Токен

Самый простой способ — вход по коду:

```bash
python main.py --login
```

Откройте ссылку из консоли, введите код и подтвердите доступ. Скрипт сохранит токен в `token.txt`.

Другие варианты:

1. Откройте https://oauth.yandex.ru/authorize?response_type=token&client_id=23cabbbdc6cd418abb4b39c32c41195d
2. Войдите и разрешите доступ.
3. Скопируйте `access_token` из адреса страницы (`#access_token=...`).

Дальше любой из вариантов:

- переменная окружения `YANDEX_MUSIC_TOKEN` или `YANDEX_TOKEN`
- файл `.env` со строкой `YANDEX_MUSIC_TOKEN=...`
- файл `token.txt` с токеном в первой строке
- флаг `--token`

## Запуск

```bash
python main.py https://music.yandex.ru/playlists/lk.12345678-1234-1234-1234-123456789abc
python main.py 'https://music.yandex.ru/users/yamusic-bestsongs/playlists/42650' --quality flac
python main.py URL1 URL2 -o music -q high --delay 8
python main.py URL --extra-sources ~/Music/old --extra-sources ~/Music/archive
```

Подходят ссылки `/playlists/<uuid>`, `/playlists/lk.<uuid>`, `/playlists/ps.<uuid>`, `/users/<логин>/playlists/<номер>` и iframe-ссылки. Несколько плейлистов можно указать через пробел.

Файлы пишутся в `downloads/<название плейлиста>/`. Уже скачанные треки пропускаются.

`--extra-sources` рекурсивно ищет непустые аудиофайлы в указанных папках. Если песня уже есть локально, скрипт копирует её в папку плейлиста и не скачивает. Если такой файл уже лежит в папке назначения, копирование не выполняется.

## Параметры

| Флаг | По умолчанию | Описание |
|------|--------------|----------|
| `-o`, `--output` | `downloads` | Каталог сохранения |
| `-q`, `--quality` | `high` | `mid` (nq), `high` (hq) или `flac` (lossless) |
| `--timeout` | `120` | Таймаут HTTP, секунды |
| `--delay` | `5` | Пауза между запросами, секунды |
| `--page-size` | `100` | Треков метаданных за один запрос |
| `--numerate-songs` | — | Добавлять номер трека в имя файла |
| `--no-skip-existing` | — | Качать заново, даже если файл уже есть |
| `--extra-sources` | — | Папка с уже имеющимися песнями; флаг можно указать несколько раз |
| `--token` | — | Токен, если не задан через env/файл |
| `--login` | — | Получить токен через вход по коду и сохранить в `token.txt` |
| `--proxy` | — | Прокси, если Яндекс отвечает 451 с текущего IP |

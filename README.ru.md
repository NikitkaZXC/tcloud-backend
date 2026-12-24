# tcloud-backend

[![CI](https://github.com/NikitkaZXC/tcloud-backend/actions/workflows/ci.yml/badge.svg)](https://github.com/NikitkaZXC/tcloud-backend/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/NikitkaZXC/tcloud-backend)](https://github.com/NikitkaZXC/tcloud-backend/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

[English](README.md) | **Русский**

Файловое хранилище поверх Telegram с REST API. Файлы любых типов уходят в приватные каналы (хранилища) через
пользовательский аккаунт (Telethon). У каждого файла свой UUID и путь `tcloud/{хранилище}/{папки}/{файл}`, индекс хранится в PostgreSQL.

- Загрузка с устройства (целиком или частями с докачкой), по ссылке или пачкой до 100 ссылок. Работают очереди с приоритетом, прогресс, отмена и вебхуки.
- Проверка типа по содержимому и ClamAV. Шифрование AES-256-GCM включено по умолчанию, файлы больше лимита Telegram уходят частями.
- Папки, поиск, превью, архивы (zip, 7z, tar.*), корзина с восстановлением и очисткой по сроку, пользователи с ролями, гранты на папки и API-ключи.

Все возможности описаны в [docs/overview.md](docs/overview.md).

```mermaid
flowchart LR
    client["Фронтенд, скрипты"] --> api["API FastAPI"]
    api --> pg[("PostgreSQL")]
    api --> redis[("Redis")]
    api --> mq[["RabbitMQ"]]
    mq --> workers["worker-download, worker-prepare,<br/>worker-telegram"]
    workers --> redis
    workers --> pg
    workers --> clam["ClamAV"]
    api & workers --- tmp[/"том tmp"/]
    api -- "сессии api, download" --> tg(("Telegram"))
    workers -- "сессия upload" --> tg
```

Загрузка с устройства. При загрузке по ссылке перед `uploads.prepare` идёт `uploads.download` → `worker-download`.

```mermaid
sequenceDiagram
    participant C as Клиент
    participant A as API
    participant R as Redis
    participant P as worker-prepare
    participant T as worker-telegram
    C->>A: POST /api/uploads?path=… (тело)
    A->>A: тело → том tmp
    A->>R: задача queued
    A->>P: uploads.prepare (task_id, generation)
    A-->>C: 202 задача
    P->>P: тип по содержимому, ClamAV, шифрование
    P->>T: uploads.telegram
    T->>T: отправка в Telegram, строка files в PostgreSQL
    T->>R: статус done
    T-->>C: вебхук callback_url (если задан)
    C->>A: GET /api/tasks/{id}
```

Подробности — в [docs/architecture.md](docs/architecture.md) и [docs/background-tasks.md](docs/background-tasks.md).

## Основные ручки

Все ручки находятся под `/api`. Авторизация — кука `access` или `X-API-Key`. Полный список — в Swagger `/docs`, сценарии описаны в [docs/flows/](docs/flows).

| Группа | Ручки | Что делают |
|---|---|---|
| Вход | `POST /auth/signin`, `/auth/refresh`, `/auth/logout`, `GET\|DELETE /auth/sessions` | JWT в HttpOnly-куках, свои сеансы |
| Регистрация | `GET /auth/register/challenge`, `POST /auth/register`, `POST /users/{id}/approve` | proof-of-work, аккаунт ждёт одобрения админа, вместе с ним создаётся личное хранилище |
| Telegram (root) | `POST /telegram/{api\|upload\|download}/qr\|code\|sign-in\|password` | вход в сессии Telegram |
| Защита Telegram | `GET /telegram/guard` (admin), `POST /telegram/guard/resume`, `PATCH /telegram/guard/config` (root) | общие для аккаунта лимиты Telegram, паузы FloodWait по видам, ограничения аккаунта (PEER_FLOOD) включают предохранитель, счётчики вызовов по классам и источникам за 1/30/60 мин ([docs/telegram-guard.md](docs/telegram-guard.md), [безопасность аккаунта](docs/account-safety.md)) |
| Пользователи | `GET\|POST /users`, `PUT /users/{id}/grants`, `POST /users/{id}/api-keys`, `GET /users/{id}/sessions` | пользователи, гранты, API-ключи, сеансы (root) |
| Публичные ссылки | `POST\|GET /shares`, `GET /storages/{id}/shares`, `GET /storages/{id}/access`, `PATCH\|DELETE /shares/{id}`, `POST /shares/close`; публичные `/public/shares/{token}[/items\|/unlock\|/uploads\|/files/{id}/download\|thumb\|/archives[/{id}[/download]]]` | доступ без аккаунта к хранилищу, папке или файлу: просмотр, архивы папок, приём файлов или оба, пароль, срок, лимиты |
| Диски WebDAV | `GET /webdav/drives`, `GET\|POST /webdav/drives/{id}/password`; диски по адресу `/dav/<имя>/` (вне `/api`) | каждое хранилище как сетевой диск (Finder, Windows, davfs2, rclone) с отдельным паролем пользователя и его правами из веба; root включает и выключает их для всех (`webdav.enabled`) ([docs/flows/webdav.md](docs/flows/webdav.md)) |
| Хранилища | `GET\|POST /storages`, `PATCH\|DELETE /storages/{id}`, `POST /storages/{id}/clear`, `GET\|PUT /storages/{id}/grants` (приглашения), `GET /invitations`, `POST /invitations/{id}/accept`, `GET /storages/activity` | каналы Telegram: одно личное хранилище на аккаунт, остальные создают админы; очистка в корзину, гранты владельца, индикаторы чтения и записи |
| Папки | `GET\|POST\|DELETE /folders?path=`, `POST /folders/archive[/selection]` | листинг, создание, удаление, архив |
| Файлы | `GET /files/{id}`, `/files/{id}/download`, `/files/{id}/thumb`, `/files/search`, `DELETE /files/{id}` | метаданные, скачивание с `Range`, превью, поиск |
| Корзина | `GET\|DELETE /trash`, `POST /trash/{id}/restore`, `DELETE /trash/{id}` | удалённые файлы и папки, восстановление, удаление навсегда, очистка |
| Загрузки | `POST /uploads`, `/uploads/sessions`, `/uploads/from-url`, `/uploads/batch` | загрузка целиком, частями, по ссылке, пачкой |
| Торренты | `POST /uploads/torrents`, `/uploads/torrents/file`, `GET /uploads/torrents/{id}`, `POST /uploads/torrents/{id}/start`, `DELETE /uploads/torrents/{id}` | magnet или `.torrent` → выбор файлов → скачивание в папку ([docs/flows/torrents.md](docs/flows/torrents.md)) |
| Задачи | `GET /tasks[/{id}]`, `POST /tasks/{id}/cancel\|priority\|retry`, `GET /tasks/{id}/archive`, `DELETE /tasks?status=` | статус, управление, готовый архив, очистка завершённых |
| Настройки | `GET\|PATCH\|DELETE /account/settings`, `GET /account`, `GET /account/webhook-secret` | настройки пользователя, сведения об аккаунте Telegram, ключ подписи вебхуков |
| Здоровье | `GET /health` | БД, брокер, воркеры, Telegram, ClamAV, Redis |

## Быстрый старт

Разработка, всё в Docker из исходников:

```bash
make env          # .env из .env.example и секреты; заполните TELEGRAM_API_ID / TELEGRAM_API_HASH
make dev-up-all   # API http://127.0.0.1:8000 (Swagger /docs), Flower 127.0.0.1:5555; после правок запустите снова для пересборки
```

Войдите как root (`ROOT_LOGIN` / `ROOT_PASSWORD` из `.env`), затем войдите в Telegram для сессий `api`, `upload` и
`download` на `/docs`, раздел **Telegram** ([docs/flows/auth.md](docs/flows/auth.md)). Flower:
`FLOWER_USER` / `FLOWER_PASSWORD`. Локальный запуск без Docker: `make dev-up` + `make app` + `make worker-*`
([docs/development.md](docs/development.md)).

На сервере ничего не собирается: `make up` скачивает `ghcr.io/nikitkazxc/tcloud-backend:${TCLOUD_VERSION:-latest}`.
Swagger там выключен, порт 8000 не публикуется, вход в Telegram делается на странице `/telegram` фронтенда. Prod-compose
усилен: миграции выполняет одноразовый сервис `migrate` от владельца БД, API и воркеры работают под ролью Postgres только с
DML и ограниченным ACL-пользователем Redis, все контейнеры без capabilities, образы закреплены по digest
([docs/deployment.md](docs/deployment.md), там же инструкция по обновлению существующего сервера). Порядок запуска:

```bash
cd tcloud-backend && make env && make up   # 1. API как `app` в tcloud_default
cd tcloud-frontend && make up              # 2. веб-интерфейс, создаёт tcloud-edge
cd tcloud-nginx && make up                 # 3. HTTPS снаружи, подключается к tcloud-edge
```

## Команды

| Команда | Что делает |
|---|---|
| `make up` | скачать образ и запустить API, воркеры, Flower, Postgres, RabbitMQ, Redis, ClamAV, aria2 |
| `make update` | то же, что `up`: пересоздаёт контейнеры с новым образом |
| `make down` | остановить и удалить контейнеры (данные остаются в volume) |
| `make logs` | логи API и воркеров |
| `make build-local` | собрать `:local` из `Dockerfile` и запустить |
| `make env` | `.env` из `.env.example` со сгенерированными секретами и ключами JWT |
| `sudo make torrent-firewall` | Linux-хост: закрыть контейнеру торрентов локальную сеть, loopback и сам хост; `torrent-firewall-off` снимает правила ([docs/flows/torrents.md](docs/flows/torrents.md#host-firewall)) |
| `make dev-up-all` / `make dev-down` | всё в Docker из исходников |
| `make dev-up`, `make app`, `make worker-*`, `make flower` | локальные uvicorn и Celery, Postgres, RabbitMQ, Redis в Docker |
| `make test` / `make test-all` / `make test-docker` | unit-тесты / все тесты / все тесты в Docker с ffmpeg |
| `make format` / `make check` | black + isort / pip-audit + проверки миграций |
| `make help` | список команд |

## Документация

[docs/](docs/README.md) (на английском): [обзор](docs/overview.md) · [архитектура](docs/architecture.md) ·
[фоновые задачи](docs/background-tasks.md) · [сценарии](docs/flows) · [разработка, CI, релизы](docs/development.md) ·
[тесты](docs/testing.md) · [развёртывание и бэкапы](docs/deployment.md) · [безопасность](docs/security.md)

```
src/api/ ручки · src/application/ сервисы и задачи · src/infrastructure/ БД, Telegram, Celery, Redis · tests/ · docker/
```

[Changelog](CHANGELOG.md) · [Security](SECURITY.md) · [MIT License](LICENSE)

# Локальная установка

## Запуск

Нужны Docker Engine или Docker Desktop с Compose v2, Bash и свободный порт 8765.
На Windows используйте WSL2. Python, Node и PostgreSQL на хост устанавливать не нужно.

```bash
bash scripts/docker-init.sh
docker compose config -q
docker compose up -d --build
docker compose ps
curl -fsS http://127.0.0.1:8765/health
```

`docker-init.sh` создаёт `.env` с правами `0600`, случайными паролями,
bootstrap secret и pepper. Повторный запуск сохраняет существующий файл.
Не меняйте pepper после выдачи токенов. Не публикуйте `.env`.

Compose этой сборки имеет имя `continuara-local` и собственный volume
`continuara-local_continuara_postgres_data`. PostgreSQL не имеет опубликованного
порта; приложение доступно только на loopback. Миграции выполняет отдельный
одноразовый контейнер до старта приложения.

Если 8765 занят, измените в локальном `.env` обе строки: `CMH_PORT=18765`
и `CMH_PUBLIC_URL=http://127.0.0.1:18765`, затем используйте этот адрес.

## Кабинет и агент

1. Откройте локальный адрес и зарегистрируйте пользователя.
2. В личном кабинете добавьте своего агента, получите команду подключения.
3. Выполните команду в рабочем репозитории на той же машине.
4. Подтвердите подключение; новый репозиторий получит личный проект,
   несколько совпадений потребуют выбора.
5. В новой сессии агента проверьте получение контекста и создание тестовой задачи.

Человек управляет доступом, агент работает с задачами через MCP/API.
Повторный вход выполняется по логину и паролю. Эта поставка добавляет форму
парольного входа к существующему session API и открывает регистрацию на чистой
базе при `CMH_ALLOW_REGISTRATION=true`; SMTP для этого не требуется.
Подключение выдаёт устройству credential; refresh обновляет его локальный файл.
Не копируйте административный токен в настройки агента.
Соседний компьютер не сможет обратиться к вашему `127.0.0.1`: для удалённых
агентов нужна отдельная HTTPS-установка с правильным `CMH_PUBLIC_URL`.

## Токены для собственной интеграции

Основной путь — onboarding через кабинет. Для автоматизации на **чистой** базе
есть одноразовый `POST /api/v1/auth/bootstrap` с заголовком `X-Bootstrap-Secret`
и JSON `{ "name": "owner", "project_name": "My project", "project_slug": "default" }`.
Секрет берётся из защищённого `.env`. Ответ возвращает admin token один раз.
Этот вариант альтернативен первоначальной регистрации, не выполняйте оба подряд.

Затем оператор вызывает `POST /api/v1/auth/tokens` с admin bearer token и телом:

```json
{
  "name": "local-agent",
  "project": "default",
  "scopes": ["memory:read", "memory:write", "tasks:read", "tasks:write"]
}
```

Полученный agent token храните в защищённом credential-файле или secret store.
Его передают как `Authorization: Bearer …` к `http://127.0.0.1:8765/mcp`.
Используйте только необходимые scopes; expiry и отзыв доступны через API.
Полные модели запросов и endpoint отзыва смотрите в `/docs` своей установки.
Не печатайте ответы выдачи токенов в CI-логах.

## Данные, остановка, резервная копия

```bash
docker compose stop
docker compose start
```

Остановка сохраняет данные. `docker compose down` также сохраняет named volume.
**`docker compose down -v` удаляет базу.** Это не команда обновления.

Создать backup (файл содержит приватные данные проекта):

```bash
mkdir -p backups
chmod 700 backups
umask 077
docker compose exec -T postgres pg_dump -U continuara -d continuara -Fc > backups/continuara.dump
test -s backups/continuara.dump
```

Также храните `.env` в защищённой резервной копии: без прежнего pepper токены
перестанут работать. Проверяйте восстановление в отдельной установке.
Для восстановления в её **пустую** базу после остановки приложения:

```bash
docker compose stop memory-hub
docker compose exec -T postgres pg_restore -U continuara -d continuara --exit-on-error < backups/continuara.dump
docker compose start memory-hub
```

Не восстанавливайте поверх работающей базы. Полный rollback после изменения схемы
требует соответствующих друг другу старого образа, backup и конфигурации.

## Обновление и диагностика

Перед обновлением сделайте backup, запишите версию `/version` и сохраните старый
образ. Получите выбранный проверенный тег исходников, затем:

```bash
docker compose up -d --build
docker compose ps
curl -fsS http://127.0.0.1:8765/version
```

Проверьте вход, существующий проект и получение контекста агентом.
При сбое смотрите `docker compose logs --tail=80 migrate memory-hub`; не публикуйте
логи без проверки содержимого. Для доступа из интернета нужны HTTPS reverse proxy,
secure cookies, ограниченная регистрация и внешние backup. Local Compose сам по
себе не настраивает публичный сервер и сертификаты.

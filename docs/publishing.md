# Публикация Continuara на GitHub

## Что нужно от владельца

1. GitHub-аккаунт и имя репозитория, например `YOUR_LOGIN/continuara`.
2. Авторизованный GitHub CLI на машине, с которой выполняется публикация,
   либо подключённая GitHub-интеграция с правом записи в выбранный репозиторий.
3. Решение публиковать подготовленный snapshot с новой историей под существующей
   Apache-2.0; подтверждение прав на публикуемый код.

Пароль GitHub и токен не нужно присылать в чат. Для CLI установите `gh` по
[официальной инструкции](https://cli.github.com/), затем выполните сами:

```bash
gh auth login --hostname github.com --web
gh auth status
```

После этого агенту достаточно дать имя `OWNER/REPO` и поручить публикацию.
Для текущей подготовки доступ к аккаунту не требуется.

## Что подготовлено

`dist/continuara-open-source/` — отдельная рабочая папка с README, кодом, тестами,
Docker Compose, лицензией, правилами участия и публичной документацией.
В ней нет истории исходного репозитория, серверного `.env`, credential-файлов,
production notes, базы и backup. Состав фиксируется в `SOURCE-MANIFEST.sha256`.
Agentation исключён вместе с его ограничительно лицензированным bundle;
браузерная разметка в этой поставке отключена.

Сборка — кандидат для проверки, не свидетельство уже состоявшейся публикации.
Перед открытием нужно просмотреть diff/состав и результат secret scan, подтвердить
лицензию, выполнить Docker-тесты и реальный сценарий кабинет → агент → новая сессия.
Известные ограничения release candidate перечислены в README, их нельзя выдавать
за уже исправленные возможности.

## Первый push

Используйте только подготовленную папку, не рабочую директорию сервера.
Не выполняйте `git add .` после локального запуска без проверки `git status`.

```bash
cd dist/continuara-open-source
git init -b main
git add .
git diff --cached --stat
git commit -m "Initial Continuara open-source snapshot"
gh repo create YOUR_LOGIN/continuara --private --source=. --remote=origin --push \
  --description "Self-hosted durable memory and project state for AI agents. MCP, REST, Docker."
```

Сначала приватный репозиторий позволяет проверить итоговый состав на GitHub.
Настройте Issues, private vulnerability reporting и защиту основной ветки;
проверьте контакты в SECURITY.md. После проверки измените видимость в
Settings → General → Danger Zone → Change repository visibility → Public.
Это действие открывает исходники всем; его выполняют после окончательного review.

README отображается на главной странице автоматически. Для About подходят topics:
`ai-agents`, `mcp`, `agent-memory`, `self-hosted`, `docker`, `python`, `postgresql`.
Скриншоты делайте только на демонстрационных данных. Не называйте rc стабильным
релизом; release notes должны явно перечислять проверенные сценарии и ограничения.

Команды сверены с [gh auth login](https://cli.github.com/manual/gh_auth_login)
и [gh repo create](https://cli.github.com/manual/gh_repo_create).

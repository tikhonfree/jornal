#!/usr/bin/env bash
# Установка и обновление бота одной командой:
#
#   curl -fsSL https://raw.githubusercontent.com/tikhonfree/jornal/main/install.sh | bash
#
# Скрипт ставит Docker (если его нет), скачивает бота, спрашивает токен и остальные
# настройки, сам узнаёт ваш Telegram ID, записывает .env и запускает бота.
# Повторный запуск той же командой обновляет бота и сохраняет настройки.

# Всё в функции main: bash дочитывает скрипт целиком до запуска, поэтому
# `curl | bash` не сломается, когда мы начнём читать ответы с клавиатуры.
main() {
  set -euo pipefail

  REPO_URL="${REPO_URL:-https://github.com/tikhonfree/jornal.git}"
  BRANCH="${BRANCH:-main}"
  DIR="${DIR:-$HOME/jornal}"
  TG_API="${TG_API:-https://api.telegram.org}"
  INPUT="${INSTALL_INPUT:-/dev/tty}"

  if [ -t 1 ]; then
    C="\033[1;36m"; G="\033[1;32m"; Y="\033[1;33m"; R="\033[1;31m"; N="\033[0m"
  else
    C=""; G=""; Y=""; R=""; N=""
  fi
  say()  { printf "${C}%s${N}\n" "$*"; }
  ok()   { printf "${G}✔ %s${N}\n" "$*"; }
  warn() { printf "${Y}! %s${N}\n" "$*"; }
  die()  { printf "${R}✘ %s${N}\n" "$*" >&2; exit 1; }

  # Ответы читаем с терминала, а не из stdin (там сам скрипт).
  exec 3<"$INPUT" 2>/dev/null || die "Нет терминала для вопросов. Запустите команду в обычном SSH-окне."
  ask() { # ask "вопрос" [значение по умолчанию] → $REPLY
    local prompt="$1" def="${2:-}"
    if [ -n "$def" ]; then prompt="$prompt [$def]"; fi
    printf "%s: " "$prompt"
    if ! IFS= read -r REPLY <&3 && [ -z "$REPLY" ]; then
      echo; die "Ввод прерван — запустите установку ещё раз."
    fi
    REPLY="$(printf '%s' "$REPLY" | tr -d '\r' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
    if [ -z "$REPLY" ]; then REPLY="$def"; fi
  }

  SUDO=""
  if [ "$(id -u)" -ne 0 ]; then
    command -v sudo >/dev/null || die "Запустите от root или установите sudo."
    SUDO="sudo"
  fi

  install_pkg() {
    if command -v apt-get >/dev/null; then
      $SUDO apt-get update -qq && $SUDO apt-get install -y -qq "$@"
    elif command -v dnf >/dev/null; then
      $SUDO dnf install -y -q "$@"
    elif command -v yum >/dev/null; then
      $SUDO yum install -y -q "$@"
    else
      die "Не знаю, как установить $* на этой системе — поставьте вручную и запустите снова."
    fi
  }

  say "📚 Установка бота «Электронный журнал Top Academy»"
  echo

  # --- 1. Git и Docker -----------------------------------------------------------
  command -v curl >/dev/null || install_pkg curl
  command -v git >/dev/null || { say "Ставлю git…"; install_pkg git; }
  if ! command -v docker >/dev/null; then
    say "Ставлю Docker (пара минут)…"
    curl -fsSL https://get.docker.com | $SUDO sh
  fi
  if ! $SUDO docker compose version >/dev/null 2>&1; then
    say "Ставлю docker compose…"
    install_pkg docker-compose-plugin
  fi
  $SUDO systemctl enable --now docker >/dev/null 2>&1 || true
  ok "Docker готов"

  # --- 2. Код бота -------------------------------------------------------------------
  if [ -d "$DIR/.git" ]; then
    say "Обновляю бота в $DIR…"
    git -C "$DIR" fetch -q origin "$BRANCH"
    git -C "$DIR" checkout -q "$BRANCH"
    git -C "$DIR" reset -q --hard "origin/$BRANCH"
  else
    say "Скачиваю бота в $DIR…"
    git clone -q -b "$BRANCH" "$REPO_URL" "$DIR"
  fi
  cd "$DIR"
  ok "Код бота на месте"

  # --- 3. Настройки ----------------------------------------------------------------------
  configure=1
  if [ -f .env ] && grep -q '^TELEGRAM_BOT_TOKEN=.\+' .env; then
    ask "Настройки уже есть. Ввести заново? (y/N)" "n"
    case "$REPLY" in y|Y|д|Д|yes|да) configure=1 ;; *) configure=0 ;; esac
  fi

  if [ "$configure" = 1 ]; then
    echo
    say "Шаг 1/4. Токен бота"
    echo "Создайте бота: откройте в Telegram @BotFather → /newbot → придумайте имя"
    echo "и username (должен заканчиваться на bot). BotFather пришлёт токен вида 123456:ABC-…"
    while :; do
      ask "Вставьте токен"
      TOKEN="$REPLY"
      if ! printf '%s' "$TOKEN" | grep -Eq '^[0-9]+:[A-Za-z0-9_-]{30,}$'; then
        warn "Это не похоже на токен. Скопируйте его из сообщения BotFather целиком."
        continue
      fi
      ME="$(curl -fsS "$TG_API/bot$TOKEN/getMe" 2>/dev/null || true)"
      BOT_USERNAME="$(printf '%s' "$ME" | grep -o '"username": *"[^"]*"' | head -1 | cut -d'"' -f4 || true)"
      if [ -n "$BOT_USERNAME" ]; then
        ok "Бот найден: @$BOT_USERNAME"
        break
      fi
      warn "Telegram не принял токен. Проверьте его и попробуйте ещё раз."
    done

    echo
    say "Шаг 2/4. Ваш Telegram ID"
    # Если бот раньше работал через вебхук, getUpdates без этого не отдаст сообщения.
    curl -fsS "$TG_API/bot$TOKEN/deleteWebhook" >/dev/null 2>&1 || true
    echo "Откройте https://t.me/$BOT_USERNAME и нажмите «Старт» (или напишите боту что угодно)."
    echo "Жду ваше сообщение до 3 минут…"
    ADMIN_ID=""
    for _ in $(seq 1 60); do
      UPDATES="$(curl -fsS "$TG_API/bot$TOKEN/getUpdates?timeout=0" 2>/dev/null || true)"
      ADMIN_ID="$(printf '%s' "$UPDATES" | grep -o '"from": *{"id": *[0-9]*' | tail -1 | grep -o '[0-9]*$' || true)"
      if [ -n "$ADMIN_ID" ]; then break; fi
      sleep 3
    done
    if [ -n "$ADMIN_ID" ]; then
      FROM="$(printf '%s' "$UPDATES" | grep -o '"username": *"[^"]*"' | tail -1 | cut -d'"' -f4 || true)"
      ok "Нашёл вас: ID $ADMIN_ID${FROM:+ (@$FROM)}"
      ask "Это вы? (Y/n)" "y"
      case "$REPLY" in n|N|н|Н|no|нет) ADMIN_ID="" ;; esac
      # Помечаем сообщения прочитанными, чтобы бот не отвечал на них после запуска.
      LAST="$(printf '%s' "$UPDATES" | grep -o '"update_id": *[0-9]*' | tail -1 | grep -o '[0-9]*$' || true)"
      if [ -n "$LAST" ]; then
        curl -fsS "$TG_API/bot$TOKEN/getUpdates?offset=$((LAST + 1))&timeout=0" >/dev/null 2>&1 || true
      fi
    fi
    while ! printf '%s' "$ADMIN_ID" | grep -Eq '^[0-9]+$'; do
      echo "Узнать свой ID можно у @userinfobot."
      ask "Введите ваш Telegram ID (число)"
      ADMIN_ID="$REPLY"
    done

    echo
    say "Шаг 3/4. Кто может пользоваться журналом"
    echo "  1 — только я"
    echo "  2 — я и люди, чьи ID я укажу (например, одногруппники)"
    echo "  3 — все, кто напишет боту (лишних можно заблокировать командой /users)"
    ask "Выберите 1, 2 или 3" "3"
    JOURNAL_USERS=""
    case "$REPLY" in
      2) ask "ID через запятую"; JOURNAL_USERS="$(printf '%s' "$REPLY" | tr -d ' ')" ;;
      3) JOURNAL_USERS="*" ;;
    esac

    echo
    say "Шаг 4/4. Дополнительно (можно пропустить — нажмите Enter)"
    echo "Канал, куда публиковать задания кнопкой «📢 В канал»: @username канала."
    echo "Бота нужно добавить в администраторы канала."
    ask "Канал"
    CHANNEL_ID="$REPLY"
    echo "Ключ Claude (console.anthropic.com) — только если нужны посты-новости в канал."
    ask "ANTHROPIC_API_KEY"
    ANTHROPIC_KEY="$REPLY"
    echo "Часовой пояс (для расписания и сводок):"
    echo "  1 — Калининград (UTC+2)      6 — Красноярск (UTC+7)"
    echo "  2 — Москва (UTC+3)           7 — Иркутск (UTC+8)"
    echo "  3 — Самара (UTC+4)           8 — Якутск (UTC+9)"
    echo "  4 — Екатеринбург (UTC+5)     9 — Владивосток (UTC+10)"
    echo "  5 — Омск (UTC+6)            10 — Новосибирск (UTC+7)"
    ask "Номер (или название вроде Asia/Yekaterinburg)" "2"
    case "$REPLY" in
      1) TIMEZONE="Europe/Kaliningrad" ;;
      2) TIMEZONE="Europe/Moscow" ;;
      3) TIMEZONE="Europe/Samara" ;;
      4) TIMEZONE="Asia/Yekaterinburg" ;;
      5) TIMEZONE="Asia/Omsk" ;;
      6) TIMEZONE="Asia/Krasnoyarsk" ;;
      7) TIMEZONE="Asia/Irkutsk" ;;
      8) TIMEZONE="Asia/Yakutsk" ;;
      9) TIMEZONE="Asia/Vladivostok" ;;
      10) TIMEZONE="Asia/Novosibirsk" ;;
      # Город или «UTC+5» бот тоже поймёт сам.
      *) TIMEZONE="$REPLY" ;;
    esac

    if [ -f .env ] && grep -q '^JOURNAL_SECRET=.\+' .env; then
      # Старый ключ оставляем, иначе сохранённые пароли не расшифруются.
      SECRET="$(grep '^JOURNAL_SECRET=' .env | head -1 | cut -d= -f2-)"
    elif command -v openssl >/dev/null; then
      SECRET="$(openssl rand -hex 32)"
    else
      SECRET="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
    fi

    umask 077
    cat > .env <<ENV
# Создано install.sh $(date '+%Y-%m-%d %H:%M'). Править можно вручную,
# после правки: docker compose up -d
TELEGRAM_BOT_TOKEN=$TOKEN
ADMIN_IDS=$ADMIN_ID

JOURNAL_ENABLED=1
JOURNAL_USERS=$JOURNAL_USERS
JOURNAL_CHECK_MINUTES=30
JOURNAL_SECRET=$SECRET
JOURNAL_WEBAPP_URL=https://journal.top-academy.ru

CHANNEL_ID=$CHANNEL_ID
ANTHROPIC_API_KEY=$ANTHROPIC_KEY
POST_TIMES=10:00,19:00
TIMEZONE=$TIMEZONE
CLAUDE_MODEL=claude-opus-5-5
CLAUDE_EFFORT=medium
ENV
    ok "Настройки сохранены в $DIR/.env"
  fi

  # --- 4. Запуск --------------------------------------------------------------------------
  if [ "${NO_START:-0}" = 1 ]; then
    ok "Готово (запуск пропущен: NO_START=1)"
    return
  fi
  echo
  say "Собираю и запускаю бота…"
  mkdir -p data
  $SUDO docker compose up -d --build
  sleep 5
  if $SUDO docker compose ps --status running --services 2>/dev/null | grep -q .; then
    TOKEN="$(grep '^TELEGRAM_BOT_TOKEN=' .env | cut -d= -f2-)"
    NAME="$(curl -fsS "$TG_API/bot$TOKEN/getMe" 2>/dev/null | grep -o '"username": *"[^"]*"' | head -1 | cut -d'"' -f4 || true)"
    echo
    ok "Бот работает и сам перезапустится после перезагрузки сервера."
    echo
    echo "  Откройте https://t.me/${NAME:-ваш_бот} и отправьте /login —"
    echo "  дальше логин и пароль от journal.top-academy.ru."
    echo
    echo "  Логи:       cd $DIR && $SUDO docker compose logs -f"
    echo "  Обновить:   запустите ту же команду установки ещё раз"
    echo "  Остановить: cd $DIR && $SUDO docker compose down"
  else
    $SUDO docker compose logs --tail 50 || true
    die "Бот не запустился — ошибка в логах выше."
  fi
}

main "$@"

#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
test -f .env || { echo "Сначала настройте бота в .env"; exit 1; }
if ! grep -q '^WIDGET_URL=https://' .env; then
  if grep -Eq '^(WIDGET_URL|COMPOSE_PROFILES)=' .env; then
    echo "Проверьте WIDGET_URL и COMPOSE_PROFILES в .env вручную."
    exit 1
  fi
  domain=${1:-}
  if [[ -z "$domain" ]]; then read -rp "Домен виджета без https://: " domain; fi
  [[ "$domain" =~ ^[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$ ]] || { echo "Нужен домен, например widget.example.org"; exit 1; }
  umask 077
  backup=$(mktemp "$HOME/jornal-env-XXXXXXXX")
  cp .env "$backup"
  echo "Копия настроек сохранена в $backup"
  printf '\nWIDGET_URL=https://%s\nCOMPOSE_PROFILES=widget\n' "$domain" >> .env
fi
docker compose config -q
docker compose up -d --build
docker compose ps

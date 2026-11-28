---
title: "Веб-процесс не должен даже косвенно импортировать пул Telethon — общий код выносится в отдельные лёгкие модули"
author: Asmadey
date: 2026-11-28
branch: phase15/task15.11-commenter-ui
cost: { minutes: 63, tokens: 732959 }
id: l-fe884c17
scope: repo
status: active
src: agent
touches:
  - CLAUDE.md
  - PROGRESS.md
  - app/api/sources.py
  - app/services/commenter_pipeline.py
  - app/services/commenter_prompts.py
  - docs/PLAN.md
  - static/index.html
  - static/js/render.js
  - static/js/sources.js
  - tests/test_115_sources_ui.py
---

## Decided
Код, который нужен и веб-процессу, и воркеру (проверка текста на ссылки/@/телефоны, промпты Комментатора по умолчанию), живёт в отдельных модулях без импорта Telethon, потому что веб, открывший MTProto-клиент на том же ключе, даёт AUTH_KEY_DUPLICATED и выбивает владельца из аккаунта.

## Tried and ruled out
Импортировать константы и функции прямо из слоя исходящих действий или конвейера Комментатора: оба тянут пул клиентов транзитивно, и трипвайер «web never imports tg_pool» падает. Так было дважды за Фазу 15 (15.6 и 15.11).

## Watch out
Импорт внутри функции (ленивый) — допустимый обход только для кода, который реально исполняет воркер; для данных, нужных вебу, выносите модуль.

In the code: app/services/content_guard.py (forbidden_content), app/services/commenter_prompts.py, tests/test_40* (test_web_never_imports_tg_pool).

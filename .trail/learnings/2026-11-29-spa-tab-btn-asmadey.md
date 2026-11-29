---
title: "Вкладки внутри секции SPA не берут класс tab-btn, а вкладка провайдера ИИ только показывает настройки"
author: Asmadey
date: 2026-11-29
branch: phase15/provider-tabs
cost: { minutes: 12, tokens: 29717 }
id: l-e935e437
scope: repo
status: active
src: agent
touches:
  - PROGRESS.md
  - docs/PLAN.md
  - static/css/main.css
  - static/index.html
  - static/js/integration.js
  - tests/test_171_llm_providers.py
  - static/js/main.js
---

## Decided
Вкладки внутри карточки делаются своими классами (provider-tabs / provider-tab), потому что класс tab-btn перехватывает переключатель разделов верхнего уровня в main.js — клик по такой вкладке уводил бы на другой раздел. Вкладка провайдера ИИ только показывает его настройки; активным провайдер становится отдельной кнопкой «Сделать активным», потому что провайдер действует на весь кабинет и случайный клик по вкладке не должен его менять.

## Tried and ruled out
Переиспользовать tab-btn для вкладок OpenRouter / Ollama Cloud — ломает навигацию разделов. Выпадающий список «Активный провайдер» отдельной карточкой — владелец попросил всё в одной секции.

## Watch out
Кнопка «Сделать активным» опирается на флаги has_*_key из /api/llm-provider: после сохранения или удаления ключа их надо перечитать, иначе кнопка не оживёт.

In the code: static/index.html (#llmProviderCard, #providerTabs), static/js/integration.js (showProvider, makeProviderActive), static/js/main.js (обработчик .tab-btn).

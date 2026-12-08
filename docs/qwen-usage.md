# Qwen: источник недельной квоты для страницы «Лимиты»

## Что читается
Официальный ответ `GET https://sg-entitlement.qwen.com/api/entitlement/agent/usage`
(веб-вход chat.qwen.ai): точный `remainingPercent` и `resetAt` (мс). Общий недельный лимит
Agent Mode / Qwen Code / Coder / Deep Research; видео отдельно. Нормализация — `pult_qwen_usage.normalize_qwen`,
выбор источника — `pult_usage.read_qwen`.

Почему не иначе:
- OAuth-токен CLI (`~/.qwen/subscription_credentials.json`, auth.qwen.ai) этот эндпоинт не принимает
  (NOT_LOGIN); в коде CLI остатка квоты нет вообще — только 402 `insufficient_quota` при исчерпании.
- Расширение в обычном Chrome (`pult_qwen_bridge.py`, мост 127.0.0.1:47450) — запасной путь:
  требует установленное расширение и открытую вкладку использования, снимок живёт 150 с.
- Google отказывает во входе из Chrome, запущенного Playwright, и из Chrome с подключённой
  CDP-сессией во время входа («браузер или приложение небезопасны»). Вход должен происходить
  в обыкновенном окне без подключений.

## Рабочая схема
1. Выделенный профиль Chrome: `.local/qwen-web-profile`, состояние входа — `.local/qwen-web-state.json`
   (только домены Qwen; создаётся читателем после успешного чтения, в Пульт и логи не попадает).
2. `pult_usage.read_qwen`: при наличии файла состояния — headless-чтение профилем
   (`pult_qwen_usage.read_qwen(profile=…)`), иначе — мост расширения.
3. Координатор (`pult_orchestra.py`, global_usage) собирает раз в 55 минут и пушит снимок на сервер;
   страница «Лимиты» показывает источник `qwen_web_entitlement`, остаток и точное время сброса.

## Первичный вход / повторный вход после истечения сессии
Штатная команда `pult_qwen_usage.py login` для входа через Google НЕ пригодна (Playwright-окно
получает отказ Google). Проверенный порядок (17.11.2026):
1. Запустить обыкновенный Chrome с выделенным профилем, без отладочного порта и без подключений:
   `"C:\Program Files\Google\Chrome\Application\chrome.exe" --user-data-dir=<pult>\.local\qwen-web-profile --no-first-run --no-default-browser-check https://chat.qwen.ai/settings/usage-billing`
2. Человек входит в chat.qwen.ai (Google либо почта/телефон с кодом). Если Chrome предлагает
   «Войти в Chrome?» — отказаться. Дождаться страницы использования с процентами.
3. Закрыть окно штатно (крестиком) — сессия сохраняется в профиле.
4. Проверить: `python -X utf8 pult_qwen_usage.py read --profile <pult>\.local\qwen-web-profile`.
   Успешное чтение само перезаписывает `.local/qwen-web-state.json`; дальше сбор автоматический.
Признак истёкшего входа в снимке: ошибка «вход не подтверждён…» — повторить шаги 1–4.

## Границы
Без платных API, Extra Usage и покупок; без модельных запросов ради опроса; секреты состояния
не выводятся и не передаются на сервер. Ошибка одного источника не ломает остальные снимки.
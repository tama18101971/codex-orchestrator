# Реестр моделей встроенных субагентов Codex

Снимок от **19.12.2026** по `functions.list_agent_models` в текущем клиенте. Проверены доступные параметры запуска. Исторические испытания восьми моделей описаны отдельно в документации дистрибутива.

| Короткий псевдоним | Псевдоним поколения | Точный ID | Допустимые значения `effort` |
| --- | --- | --- | --- |
| `luna` | `luna-6` | `gpt-6-luna` | `low`, `medium`, `high`, `xhigh`, `max` |
| | `luna-5.6` | `gpt-5.6-luna` | `low`, `medium`, `high`, `xhigh`, `max` |
| `sol` | `sol-6.2` | `gpt-6.2-sol` | `low`, `medium`, `high`, `xhigh`, `max`, `ultra` |
| | `sol-6.1` | `gpt-6.1-sol` | `low`, `medium`, `high`, `xhigh`, `max`, `ultra` |
| | `sol-6` | `gpt-6-sol` | `low`, `medium`, `high`, `xhigh`, `max`, `ultra` |
| `terra` | `terra-6.1` | `gpt-6.1-terra` | `low`, `medium`, `high`, `xhigh`, `max`, `ultra` |
| `astra` | `astra-6.2` | `gpt-6.2-astra` | `low`, `medium`, `high`, `xhigh`, `max`, `ultra` |
| | `astra-6.3` | `gpt-6.3-astra` | `low`, `medium`, `high`, `xhigh`, `max`, `ultra`, `persistent` |
| | `astra-6` | `gpt-6-astra` | `low`, `medium`, `high`, `xhigh`, `max`, `ultra` |

Короткие псевдонимы закреплены за указанными ID. Добавляй новые поколения отдельными строками с однозначным псевдонимом поколения. Перенос короткого псевдонима требует явного решения. Полный ID из живого списка допустим и без строки в таблице. При отсутствии инструмента списка таблица служит предварительным снимком.

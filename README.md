# agentic-workflow

Подход к работе с LLM-агентами: общий файл инструкций, пример проектного файла и MCP-мост к Antigravity CLI.

## Подход

Человек ставит цель, ограничения и признак готовности и принимает результат. Сессия сама выбирает порядок действий, модель, усилие и других агентов.

| Уровень | Содержание | Где лежит |
|---|---|---|
| Общие инструкции | Ведение диалога, поручения другим агентам, проверка результата | [AGENTS.md](AGENTS.md) |
| Инструкции проекта | Назначение, доступы, расположение спецификаций и команды проверки | Репозиторий проекта, [пример](examples/project/AGENTS.md) |
| Навыки | Предметные знания и повторяющиеся процедуры, оформленные после решённой задачи | Репозиторий проекта |
| Запреты | Права доступа и хуки среды | Настройки среды |

В инструкции попадает то, чего агент не узнает из кода и документации. Каждая строка занимает контекст каждой сессии, поэтому строка, без которой результат не меняется, удаляется.

## Подключение

| Среда | Общие инструкции | Инструкции проекта |
|---|---|---|
| Claude Code | `~/.claude/CLAUDE.md` | `AGENTS.md`; если в проекте есть `CLAUDE.md`, он содержит строку `@AGENTS.md` |
| Codex | `~/.codex/AGENTS.md` | `AGENTS.md` |
| Antigravity | `~/.gemini/AGENTS.md` | `AGENTS.md` |

Сессия читает оба файла и складывает их. Противоречия между ними агент разрешает произвольно, поэтому одно правило записывается в одном файле. Облачная сессия Claude Code видит только файлы репозитория.

## Мост Antigravity CLI

[agy_bridge.py](tools/agy/agy_bridge.py) подключает Antigravity CLI (`agy`) к MCP-клиенту: запускает и продолжает сессии, показывает ход, журналы и останавливает работу. [agy_bridge.ps1](tools/agy/agy_bridge.ps1) запускает мост в Windows.

```powershell
python -m pip install "mcp>=2,<3"
.\tools\agy\agy_bridge.ps1 -Workspace "C:\projects\example"
```

Проверка: `python -m unittest discover -s tests -v`.

## Архив

- [skills-9373263.zip](archive/skills-9373263.zip): навыки `orchestrate`, `planner`, `implementer`, `reviewer` и адаптеры ролей.
- [workflow-2436e37.zip](archive/workflow-2436e37.zip): предыдущая версия комплекта и снимки установленных копий.

## Источники

- [Prompting Claude Opus 5.6](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-opus-5-6)
- [Getting the most out of Opus 5.6](https://claude.dev/blog/getting-the-most-out-of-opus-5-6/)
- [Prompting Claude Fable 5.2](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-fable-5-2)
- [Prompting GPT-6.2 in Codex](https://learn.chatgpt.com/guides/prompting-gpt-6-2-astra)
- [Claude Code: память и файлы инструкций](https://code.claude.com/docs/en/memory)
- [Claude Code: субагенты](https://code.claude.com/docs/en/sub-agents)
- [Claude Code: навыки](https://code.claude.com/docs/en/skills)

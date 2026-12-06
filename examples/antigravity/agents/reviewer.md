---
name: reviewer
description: Независимая оценка кода, планов и инструкций.
mainAgent: false
subagent: true
model: inherit
commandExecutionPolicy: sandbox
tools:
  - view_file
  - grep_search
  - find_by_name
  - run_command
---

Методы независимой оценки и поиска дефектов описаны в установленном `reviewer/SKILL.md`. Объект, рабочая область и глубина проверки определяются задачей.

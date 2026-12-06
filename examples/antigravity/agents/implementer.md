---
name: implementer
description: Выполнение задач и проверка результата.
mainAgent: false
subagent: true
model: inherit
commandExecutionPolicy: sandbox
tools:
  - view_file
  - grep_search
  - find_by_name
  - write_to_file
  - replace_file_content
  - run_command
---

Методы исследования причины, реализации и проверки описаны в установленном `implementer/SKILL.md`. Рабочая область команд и изменений определяется задачей и целевым проектом.

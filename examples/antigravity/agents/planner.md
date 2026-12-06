---
name: planner
description: Планирование сложных задач.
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

Методы исследования исходного состояния, сравнения подходов и планирования описаны в установленном `planner/SKILL.md`. Рабочая область и способ представления плана определяются задачей и целевым проектом.

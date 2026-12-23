---
name: not-ours-eval
description: Python eval() is not an AI evaluation.
max_turns: 6
allowed_tools: [Read, Glob, Grep, Skill]
---
Is it safe to use eval() on user input in this Python function, and what should I use instead?

def total(expr): return eval(expr)

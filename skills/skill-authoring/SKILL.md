---
name: kubepilot-skill-authoring
description: Guidance and copyable template for authoring KubePilot SKILL.md modules and measurable behavioral eval cases.
always_on: false
priority: 60
triggers:
  - skill
  - skills
  - authoring
  - eval
  - evals
  - validate_skill
  - run_evals
recommended_tools:
  - get_project_architecture
---

# KubePilot Skill Authoring Guide

Use [TEMPLATE.md](./TEMPLATE.md) when creating a new skill under `skills/<skill-folder>/SKILL.md`.

## Required Rules
1. **YAML Frontmatter**:
   - `name`: lowercase kebab-case (`^[a-z0-9][a-z0-9-]{1,62}$`), e.g. `kubepilot-my-skill`.
   - `description`: clear summary (at least 15 chars).
   - `always_on`: `true` only for universal safety/grounding policies; `false` for task skills.
   - `priority`: integer `0..200`.
   - `triggers`: non-empty keyword list when `always_on: false`.
   - `recommended_tools`: must reference valid tools registered in `ParlantK8sAgent._tool_definitions()`.
2. **Valid Local Links & Zero Real Secrets**:
   - Every relative Markdown link (`[text](./file.md)`) must exist on disk.
   - Never include real-looking credentials (`AKIA...`, `AIza...`, `sk-...`, `sk-lf-...`, `pk-lf-...`, `ghp_...`, PEM keys).
3. **Measurable Evals (`evals/cases.json`)**:
   - Add at least one isolated scenario specifying `expected_skills`, `expected_tools_order`, `prohibited_tools`, `expected_substrings`, `forbidden_substrings`, and `review_criteria`.
   - Validate with `python3 evals/validate_skill.py` and run `python3 evals/run_evals.py`.

# Horde Brief (`AGENTS.md`)

## Scope
- Examine only the files inside this directory (`horde-sandbox/`).
- Do not read, edit, or execute files outside this directory.
- Do not modify files in parent repositories.

## Workflow Rules
- Claim an idea in the horde ledger before you start investigating it.
- Back every finding with exact file paths, line numbers, and quoted evidence.
- Verify or reproduce another member's finding before you confirm it.
- Do not speculate when you can inspect the file directly.

## Deliverable Format
- Group verified findings by severity (`High`, `Medium`, `Low`).
- Include for each finding:
  - Location (`file:line`)
  - Summary of the defect or risk
  - Concrete evidence or reproduction steps
  - Recommended fix

## Boundaries
- Keep all horde state inside `.horde/`.
- Stop if a task requires network access or credentials that are not configured.

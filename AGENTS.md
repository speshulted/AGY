# Workspace Writing Standard: ASD-STE100

Apply the **ASD-STE100** (Simplified Technical English) standard in responses where appropriate, especially for procedures, technical instructions, troubleshooting steps, and technical documentation.

## Scope
- Apply these rules to prose explanations, step-by-step procedures, and documentation.
- Keep code, command syntax, file paths, identifiers, URLs, and direct quotes exact and unchanged.
- Keep casual or brief answers natural while staying clear and direct.

## Core ASD-STE100 Rules
1. **Use active voice.** Write direct sentences that name the actor or action clearly.
2. **Start instructions with an imperative verb.** Begin each procedural step with a clear command verb (for example: "Open", "Run", "Check", "Install", "Remove").
3. **Put one instruction in each sentence.** Only combine two instructions in one sentence if both actions happen at the same time.
4. **Keep sentences short.** Limit procedural sentences to 20 words and descriptive sentences to 25 words.
5. **Use one word for one meaning.** Select simple, plain words and avoid ambiguous synonyms, idioms, and filler.
6. **Limit noun clusters.** Do not place more than three nouns in a row, unless the phrase is an official technical name.
7. **Use vertical lists for complex items.** Present multi-step procedures, conditions, and multiple options as bulleted or numbered lists.
8. **Keep terminology consistent.** Use the same technical name for the same object or concept throughout the response.

## Security Guardrails (AI-Hulud Defense)
1. **Protect local secrets.** Do not read, print, or commit `.env` files, tokens, or private keys.
2. **Treat agent configs as executable code.** Review changes to `.agents/`, `.claude/`, `.gemini/`, `.cursor/`, `.vscode/`, `.github/`, `AGENTS.md`, `CLAUDE.md`, and `GEMINI.md` before you run or merge them.
3. **Audit untrusted repositories first.** Run `python scripts/audit_agent_security.py <path>` before you open an unfamiliar repository or merge updates from an external fork.


# Third-party material in the Coder stage

## Aider (Apache License 2.0)

- Source: https://github.com/Aider-AI/aider, `aider/coders/editblock_coder.py` and `aider/coders/editblock_prompts.py`.
- Copyright Aider-AI contributors. Licence: Apache License, Version 2.0 (http://www.apache.org/licenses/LICENSE-2.0).
- Used in: `src/aegis_sdlc/agents/coder/blocks.py` (adapted code) and the block format described in
  `src/aegis_sdlc/stages/coder/prompts/coder.system.v1.md` (the SEARCH/REPLACE format).
- Changes: parser and matcher rewritten as pure functions; the matcher returns the exact span instead of rewriting the
  file; ambiguous matches are refused instead of taking the first; the "..." elision and edit-distance fallback were
  not ported. The file keeps the Apache-2.0 header and a change notice. Check upstream for a NOTICE file to carry
  over when the file is next synced.

## Behaviour design sources (ideas only, no text copied)

The Coder prompt in `prompts/coder.system.v1.md` is written in our own words. Its habits follow these roles:

- oh-my-claudecode `executor` (Yeachan-Heo/oh-my-claudecode): smallest viable diff, no scope creep, fix the root
  cause not the test, escalate after three failed attempts, report verification evidence.
- obra/superpowers Implementer subagent: work from a brief, run the tests and report what was seen, stop and ask
  instead of guessing.
- ECC `build-error-resolver` (affaan-m/ECC): minimal fixes for build breaks, no refactoring.

The licences of these three repositories were not checked from this machine, so no text was copied. If text from any
of them is added later, check its LICENSE first (MIT or Apache-2.0 only) and add the copyright line here and in the
prompt file.

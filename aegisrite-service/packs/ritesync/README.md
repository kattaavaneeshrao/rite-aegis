# RiteSync pack

Sample pack for the RiteSync product: fault catalog, vocabulary, golden questions and replay data.

## Detection rules are provisional

Six faults carry a `detection` block in `knowledge/catalog/faults/`: **F01, F03, F04, F05, F19 and F20**.
They were written from RiteSync's error document and from candidate lines in the DEV logs.

The RiteSync team has not yet confirmed that these are the POC rules (decision D1 in
`project-docs/p3-incident-to-solution/detection-plan.md`), or the `error_code` and `event` values they match on.
Until they do:

- Treat the six rules as working drafts. They are enough to run and test detection, but not a statement of what
  RiteSync considers a fault.
- Keep the detection agent in `shadow` mode (the default) for anything that reads real logs, so a wrong rule
  proposes nothing that can run.
- When RiteSync confirms or changes the list, edit the `detection` blocks here and remove this section.

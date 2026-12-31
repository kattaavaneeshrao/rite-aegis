# Project Docs

This folder is the local source of truth for feature-by-feature documentation before anything is published or shared elsewhere.

If `project-docs/` is missing in a fresh checkout or new workspace, create it before writing docs.

## Rules

- Keep documentation scoped to one feature package whenever possible.
- Create or update docs under `project-docs/[feature-slug]/`.
- If a request spans multiple features, split the documentation into separate feature-scoped pages or page trees instead of mixing them into one document.
- Update the matching docs package whenever the feature changes.
- Record major documentation decisions in `project-management/decision-log.md`.

## Suggested Structure

```text
project-docs/
  [feature-slug]/
    README.md
    setup.md
    reference.md
    migration.md
```

## Notes

- Markdown remains the working format in this repo.
- The docs should be written so they can be reviewed feature by feature and updated incrementally as the feature evolves.

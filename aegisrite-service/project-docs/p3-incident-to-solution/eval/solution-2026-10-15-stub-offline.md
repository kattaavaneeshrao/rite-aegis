# Solution evaluation, 2026-10-15 15:44 UTC

- **Labelled set:** `../packs/ritesync/eval/solution.jsonl` (16 cases)
- **Model:** stub
- **Result:** PASSED (the fault's plan in at least 90% of known faults, every citation retrieved, at least 2 citations per known fault)

| Measure | Value |
|---|---|
| Recommended plan matches the fault's | 100% of 12 |
| No action where none fits | 4 of 4 |
| Citations retrieved, as first written | 100% |
| Known faults with too few citations | 0 |
| Drafts rejected (failed validation twice) | 0 |
| Model unavailable | 0 |
| Faithfulness (judged) | skipped on the stand-in model |

## Cases

| Case | Rule | Expected plan | Recommended | Citations | Path | Right | Note |
|---|---|---|---|---|---|---|---|
| sol-f01-inv-supply | F01 | A01 | A01 | 2 | straight | yes |  |
| sol-f01-text-table | F01 | A01 | A01 | 2 | straight | yes |  |
| sol-f01-repeated | F01 | A01 | A01 | 2 | straight | yes |  |
| sol-f03-ap-invoices | F03 | A01 | A01 | 2 | straight | yes |  |
| sol-f03-po-lines | F03 | A01 | A01 | 2 | straight | yes |  |
| sol-f04-po-headers | F04 | A02 then A03 | A02 then A03 | 2 | straight | yes |  |
| sol-f04-gl-balances | F04 | A02 then A03 | A02 then A03 | 2 | straight | yes |  |
| sol-f05-wms | F05 | A01 | A01 | 2 | straight | yes |  |
| sol-f19-gl-je-lines | F19 | A06 then A03 | A06 then A03 | 2 | straight | yes |  |
| sol-f19-xla-lines | F19 | A06 then A03 | A06 then A03 | 2 | straight | yes |  |
| sol-f20-po-lines | F20 | A04 | A04 | 2 | straight | yes |  |
| sol-f20-gl-je-lines | F20 | A04 | A04 | 2 | straight | yes |  |
| sol-u01-ora01017 | U01 | none | none | 0 | investigate | yes |  |
| sol-u01-kup04040 | U01 | none | none | 0 | investigate | yes |  |
| sol-u01-ora04031 | U01 | none | none | 0 | investigate | yes |  |
| sol-u01-heartbeat | U01 | none | none | 1 | investigate | yes |  |

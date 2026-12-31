---
title: RiteSync fault runbook
component_ids: [ritesync]
---
# RiteSync fault runbook

What each fault Aegis can detect means, and the standard fix. Tiers: auto (Aegis fixes it), approve (a person approves first), human (a person fixes it), inform and investigate (a person looks).

## F01 502 Bad Gateway on one table

Component: Fusion BIP. Default tier: auto. Severity: medium.

What it means. Fusion BI Publisher returned 502 Bad Gateway for one table's extract. It is usually a short hiccup on the Fusion side; the table's data is not affected, only this run failed.

Standard fix. Re-queue the table (IncrementalLoad, or IntialLoad for full-refresh tables) with a growing wait between tries (runbook R1).

From the error document. Which load to re-queue depends on the table's ATTRIBUTE9 in RITE_MASTER_SYNC: FULL Refresh means an initial load, empty means incremental. For example `UPDATE RITE_MASTER_SYNC SET request_type = 'IntialLoad' WHERE REQUEST_ID IN (...)` or `UPDATE RITE_MASTER_SYNC SET request_type = 'IncrementalLoad' WHERE REQUEST_ID IN (...)`. Note RiteSync's own spelling, IntialLoad. Seen on STALLION_PROD and SUMMIT_PROD (request 1946), and on every other error sheet but SUNRUN_WMS. Aegis's action: A01, with the table's configured load type.

## F02 Fusion outage or quarterly patching

Component: Fusion BIP. Default tier: auto. Severity: critical.

What it means. Fusion answers 502/503 for many tables at once, or its login check fails: Fusion is down or being patched.

Standard fix. Pause all re-queues for the environment instead of hammering Fusion, then release them in batches once two logins in a row succeed.

## F03 Invalid BIPSessionToken

Component: Fusion BIP. Default tier: auto. Severity: medium.

What it means. The BI Publisher session token was invalid when the extractor created its data model (validateSession Failure). The session expired or was dropped; the data is fine.

Standard fix. Re-queue the table with its current load type; a new session is opened on the next run (runbook R2).

From the error document. Keep the load type the table's request_type in RITE_MASTER_SYNC already has: `UPDATE RITE_MASTER_SYNC SET request_type = 'IntialLoad' WHERE REQUEST_ID IN (...)` for an initial-load table, `UPDATE RITE_MASTER_SYNC SET request_type = 'IncrementalLoad' WHERE REQUEST_ID IN (...)` for an incremental one. Seen on STALLION_PROD and SUNRUN_DEV. Aegis's action: A01.

## F04 Leftover data model: ".xdm already exists"

Component: Fusion BIP. Default tier: auto. Severity: medium.

What it means. A data model (.xdm) from an earlier run was left in the service account's BI Publisher catalogue, so creating the new one failed with "already exists".

Standard fix. Delete that exact .xdm/.xdo, then run an initial load of the table; large tables (over 1 million rows in Fusion) need approval first (runbook R3).

From the error document. Sign in to Fusion, go to Reports & Analytics, then the Catalog and the ConverRite folder, and delete the files named with the table's request id (for example `2404_0.xdm` for request 2404). Then run an initial load: `UPDATE RITE_MASTER_SYNC SET request_type = 'IntialLoad' WHERE REQUEST_ID IN (...)`. Seen on six of the eight error sheets. Aegis's plan: A02 (remove the leftover object, its file name taken from the error line), then A03 (initial load).

## F05 WMS CSV fetch returns 404

Component: Extractor (WMS). Default tier: auto. Severity: medium.

What it means. The WMS source returned 404 for the CSV file the extractor asked for.

Standard fix. Re-queue as IncrementalLoad (runbook R4).

From the error document. The line reads "Error while connecting to get CSV file from WSM source. Status code: 404". Re-queue it incrementally: `UPDATE RITE_MASTER_SYNC SET request_type = 'IncrementalLoad' WHERE REQUEST_ID IN (...)`. Seen on SUNRUN_WMS. Aegis's action: A01 with load_type IncrementalLoad.

## F06 BIP busy (503, ServerBusy, thread limit)

Component: Fusion BIP. Default tier: auto. Severity: medium.

What it means. Fusion BI Publisher is busy: it refused the request because its thread or concurrency limit is reached. The data is fine; Fusion needs a moment.

Standard fix. Re-queue the table after a longer wait than for a 502 (1, 2, then 4 minutes, each spread a little so tables do not return together).

## F08 Table overdue

Component: Extractor. Default tier: auto. Severity: medium.

What it means. The table has not been extracted within its sync frequency (plus tolerance). If many tables are late at once, the extractor itself is lagging.

Standard fix. Re-queue the late table; if many are late, restart the extractor (with approval).

## F09 Stuck in Processing

Component: Extractor. Default tier: approve. Severity: medium.

What it means. The table has been in Processing longer than it normally takes (judged against its own recent runs) and the extractor has written no log line for it lately.

Standard fix. Reset it to its last load type so the extractor picks it up again (with approval).

## F10 Report has an incremental issue

Component: Extractor. Default tier: human. Severity: medium.

What it means. A report's incremental extract is wrong in a way that no re-queue or setting repairs.

Standard fix. A change in the code, by the report's owner (runbook R7). Aegis proposes no action and routes the incident to the owner.

From the error document. "IF THE REPORT HAVING THE INCREMENTAL ISSUE: Need to Some Change in the Code." Seen on STALLION_PROD and SUMMIT_PROD.

## F11 REQUEST_TYPE written as "InitialLoad"

Component: Ops dashboard. Default tier: auto. Severity: low.

What it means. REQUEST_TYPE was written as "InitialLoad". RiteSync only recognises the spelling "IntialLoad", so the table would never be picked up.

Standard fix. Rewrite it to "IntialLoad".

## F12 Service stopped or port closed

Component: Kafka / ZooKeeper. Default tier: approve. Severity: high.

What it means. A pipeline service (Kafka or ZooKeeper, the loader, the extractor or the backend) is stopped, so extracted files are not being loaded.

Standard fix. Restart the service (ZooKeeper before Kafka), with approval, and check it comes back.

## F13 Consumer lag growing

Component: Kafka. Default tier: inform. Severity: medium.

What it means. Kafka consumers are falling further behind: the number of waiting messages stayed above the limit for the whole check window and did not go down. Data reaches the target late.

Standard fix. A person checks that the loader is running and the target database is not slow. Restart the loader only if it is idle while the lag grows. The incident closes by itself once the lag is back under the limit.

## F14 Load message lost

Component: Kafka / Loader. Default tier: investigate. Severity: high.

What it means. Extraction finished and the load message was published, but the loader never consumed it: the table sits in EXTRACTIONCOMPLETED with an UNPROCESSED load row.

Standard fix. Re-sync the missing window. A plain re-queue would skip it, because the watermark already moved on.

## F16 Disk at 80% or more

Component: SFTP staging. Default tier: approve. Severity: medium.

What it means. The staging filesystem (where extract files wait for the loader) is 80% full or more.

Standard fix. Purge staging files older than 2 days that no unprocessed load still needs (with approval).

## F18 File cut off mid-transfer

Component: SFTP staging. Default tier: approve. Severity: medium.

What it means. The loader received a file that ends in the middle (unexpected end of file, or an interrupted transfer). Sentinel sees this from the error text; it cannot yet compare the file with the line count BI Publisher reported.

Standard fix. Re-sync the affected window so the file is extracted and transferred again (with approval).

## F19 "Incorrect syntax near ','" on insert

Component: Loader (MSSQL). Default tier: approve. Severity: medium.

What it means. The MSSQL target rejected the insert with "Incorrect syntax near ','": the table has no primary key or ORDER_BY, so the generated statement is incomplete.

Standard fix. Set ORDER_BY to the table's primary key (or FULLREFRESH if there is none) and run an initial load (runbook R5, with approval).

From the error document. Check the ORDER_BY column in RITE_MASTER_SYNC. If it names no ROW_ID or primary key, add ROWID or the primary key. If the table has neither, set ATTRIBUTE9 to FULLREFRESH instead; the table then syncs by itself. Then run an initial load: `UPDATE RITE_MASTER_SYNC SET request_type = 'IntialLoad' WHERE REQUEST_ID IN (...)`. Aegis's plan: A06 (set ORDER_BY) then A03 (initial load), or, for a table without a key, A05 (set full refresh) then A03.

## F20 Duplicates by primary key

Component: Loader. Default tier: approve. Severity: medium.

What it means. The target rejected rows with duplicate primary keys.

Standard fix. Rewind the watermark to just before the failed batch (the last good watermark minus a safety margin) and let the next load repair the rows (runbook R6, with approval). If that fails, the next try goes further back, up to 2 days.

From the error document. Only for duplicates by primary key: set EXTRACTION_TIME back about 2 days, request_type to IncrementalLoad and SYNC_PERIOD to the current GMT time, and enable the ROW_ID: `UPDATE RITE_MASTER_SYNC SET EXTRACTION_TIME = TO_TIMESTAMP('<2 days ago>', 'YYYY-MM-DD HH24:MI:SS.FF'), request_type = 'IncrementalLoad', sync_period = '<GMT now>' WHERE request_id IN (...); commit;`. The alternative: set the table's Attribute2 to T, and it syncs the data by itself. Seen on STALLION_PROD and SUMMIT_PROD. Aegis's action: A04 (rewind watermark, at most 48 hours). Aegis has no action for the Attribute2 alternative; a person does it.

## F21 Duplicates by ROW_ID

Component: Loader. Default tier: investigate. Severity: medium.

What it means. The target has duplicate ROW_ID rows.

Standard fix. A person decides: duplicates by ROW_ID need a manual decision, and rewinding the extraction time doesn't repair them (runbook R6). Aegis proposes no action.

From the error document. Duplicates by ROW_ID need a manual decision: rewinding the extraction time doesn't repair them. A person checks which rows are duplicated and decides how to repair them. Aegis proposes no action for this fault.

## F22 LOADERERROR with an unknown cause

Component: Loader. Default tier: investigate. Severity: high.

What it means. The loader failed with an error that matches no known rule.

Standard fix. The AI diagnoses it from the logs; a person decides. The failed window can be re-synced once fixed.

## F23 Schema drift (new or longer column)

Component: Target. Default tier: investigate. Severity: high.

What it means. The target column is too small for the data now arriving (ORA-12899), or a new column appeared: the source schema changed.

Standard fix. A DBA widens or adds the column (Sentinel drafts the DDL and sizes it with 10% headroom), then the failed window is re-synced.

## F27 Rows missing in target

Component: Data. Default tier: inform. Severity: medium.

What it means. A reconciliation scan found rows that exist in Fusion but not in the target.

Standard fix. Re-sync the affected windows for the table, then check the row counts match (a person starts this).

## F28 Deletes not carried to the target

Component: Data. Default tier: inform. Severity: medium.

What it means. A reconciliation scan found rows in the target that were deleted at the source.

Standard fix. A person removes those rows from the target; Sentinel cannot delete target rows yet.

## F29 Same table kept failing at the same watermark

Component: Any. Default tier: auto. Severity: high.

What it means. The same table kept failing at the same watermark: retrying is not fixing it. Fusion and network errors get one more try (4 in all); a data or schema error stops after 2, because the same retry fails the same way.

Standard fix. Stop retrying and put the table OnHold (circuit breaker); a person looks at it.

## F30 Unreachable, or archiver stuck (ORA-00257, seen 21 Sep)

Component: Control DB. Default tier: human. Severity: high.

What it means. Sentinel cannot use the control database: it is unreachable, or its archive log area is full (ORA-00257), so it stops accepting work.

Standard fix. A DBA frees the archive log area or restores the connection. Sentinel and RiteSync recover once it answers.

## F31 Connection pool exhausted

Component: Control DB. Default tier: human. Severity: high.

What it means. The control database refuses new connections: its connection pool or process limit is used up.

Standard fix. A DBA finds and recycles the sessions holding the connections, then checks the pool size.

## F36 New log pattern

Component: Any. Default tier: inform. Severity: medium.

What it means. An error or warning appeared in the logs that Sentinel has not seen before (or is suddenly much more frequent) and that no known fault explains.

Standard fix. Informational. Sentinel records it and the AI comments on it; it closes by itself when the pattern stops. If it keeps coming, it can become a new rule.

## F37 Sentinel itself unhealthy

Component: Sentinel. Default tier: auto. Severity: high.

What it means. Sentinel cannot read one of its sources (a log file or the control database), so it may miss problems.

Standard fix. Check the source is up and reachable; Sentinel recovers by itself once it can read it again.

# Rolling-compatible migrations

Migration history, serialization, and the rolling deployment order behind
the "Conditional references" table in `SKILL.md`. "Verify and finish"
is also a `SKILL.md` section.

## Deploy migrations in compatible phases

Use one migration history. Store checksums. Never edit a migration that ran in
any shared environment, because its checksum and applied state no longer match.
Add a forward migration that corrects it.

Serialize migration execution with one deployment job or a database advisory
lock. Do not let every application instance race to migrate on startup. Give
the runner a finite lock wait and statement timeout. Record the applied
version, checksum, start time, finish time, and failure.

For a rolling deployment, keep one source of truth until the cutover.

1. **Expand.** Add the new representation without breaking old readers or writers.
2. **Synchronize.** Cover every writer before you copy the first batch.
   Use a database trigger, atomic writes from all deployed versions, or a
   change log with a replay position. Include inserts, updates and deletes.
   A new binary alone cannot cover a writer that still runs the old binary.
3. **Backfill.** Copy rows in bounded, resumable batches. Use a version check
   or read and update the current row in one statement. A stale batch must
   not overwrite a newer value or restore a deleted row.
4. **Verify.** Drain old writers or fence them at the database. Apply all
   changes through the cutover position. Check missing, extra and mismatched
   rows in a consistent snapshot. Keep synchronization active through the
   switch, or pause writes until it finishes.
5. **Switch.** Change readers only after the checks pass. Keep both forms
   current while a rollback can restore old readers.
6. **Contract.** Verify adoption. Remove obsolete fields and synchronization
   in a later deployment after the rollback window closes.

Test with two connections. Pause the copy after one batch. Use the old writer
to update a copied row, delete another row and insert a row behind the copy
cursor. Resume twice.
Compare both representations before the first new read. Disable synchronization
in the negative test and require the comparison to block the switch.

Do not add a required column with no safe value while old binaries still write
the table. Do not rename or drop an object while old binaries still use it.
Keep the expand state compatible with both the old and new application.

Build large indexes with the engine's online or concurrent mode when required.
Put non-transactional DDL, such as PostgreSQL `CREATE INDEX CONCURRENTLY`, in
its own migration (sqlx: first line `-- no-transaction`) and make its restart
behavior explicit. Inspect invalid or partial artifacts after a failed run.
MySQL DDL commits implicitly, so a multi-statement MySQL migration is not
atomic.

For a destructive migration, verify a restore path and measure the lock and
rewrite cost on production-shaped data. A rollback file is not a backup. Data
removed by a down migration can be unrecoverable.

Use the repository's migration tool. The target rules in "Verify and finish"
apply to every mutating command. Read the
[sqlx section](engine-and-driver-notes.md#sqlx) of the reference
for the `sqlx migrate` commands when the repository uses sqlx.

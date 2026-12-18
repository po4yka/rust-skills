# Respond to a malicious advisory

Read this when an advisory has `categories = ["malicious"]`. Build scripts and proc macros
run at compile time, and rust-analyzer runs both when it loads the workspace. A runtime
payload can run under `cargo test`.

The `cargo audit` terminal report does not show the category. For a malicious release
cargo-audit 0.22.2 prints `Solution: No fixed upgrade is available!`, even when the advisory
lists newer `unaffected` versions. Use the advisory data to select a version. The terminal message can change between releases. Read the
category and the `unaffected` ranges with the `--json` filter in `references/incidents.md`.

## Contain and report

1. Stop builds, tests and IDE execution. Do not load the suspect workspace
   to investigate it. Alert the owner immediately. Report affected versions,
   hosts, CI runs and the time window. Separate possible exposure from
   confirmed execution.
2. Preserve the original lockfile, package checksums, relevant logs and cache
   IDs under the incident policy. Redact secrets. Ask the owner to isolate
   affected hosts and rotate credentials from a clean environment.
3. Block reuse of suspect caches, including restore prefixes, vendor copies and
   compiler caches. A new cache key alone does not prevent fallback restores.
   Get authorization before changing shared services or credentials.

## Remove the affected package from the graph

Work in an isolated, clean environment. Review repository configuration before
running Cargo. Do not execute package code. If an unaffected release exists,
select a reviewed version with `cargo update -p <crate>@<bad-version> --precise <safe-version>`.
Adjust the manifest if necessary. Otherwise remove the dependency and any path
that introduces it. Inspect the complete lockfile diff, including transitive
packages the release added.

Run this check for each affected name and version. Set `crate` and `bad` first.
For complete removal, omit the version predicate. Use a separate run for each
workspace and lockfile. Check optional feature sets with the same policy.

```bash
set -euo pipefail
cargo metadata --locked --format-version 1 |
  jq -e --arg name "${crate:?}" --arg version "${bad:?}" '
    (.resolve.nodes | length > 0) and (.packages | length > 0) and
    all(.packages[]; .name != $name or .version != $version)'
```

Also check every `[[package]]` in `Cargo.lock` for inactive dependencies.
A failed resolve, empty output or parse error leaves the graph unverified.
Do not infer absence from a failed inverse `cargo tree` query.

## Clean only the authorized copies

List affected registry cache files, source directories, build outputs and CI
cache IDs. Match package name, version, source and affected jobs against the
incident evidence. List GitHub Actions caches with `gh cache list --repo <owner/repo>`.
Include all pages and relevant refs. Preserve the list before cleanup.

Request permission for the exact paths and cache IDs. After approval, delete
each selected cache with `gh cache delete <cache-id> --repo <owner/repo>`.
Do not clear the repository or a shared target directory. Compare the inventory
after cleanup. Require each affected ID to be absent and an unrelated control
ID to remain. Report missing access or incomplete coverage. Resume builds only
on a clean runner after the owner clears containment and dependency review passes.

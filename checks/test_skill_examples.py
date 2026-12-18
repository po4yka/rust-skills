#!/usr/bin/env python3
"""Execute the published examples against local files, SQLite and the locked Rust crates."""
from contextlib import closing
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest

from gen import blocks_of
from release_regressions import HERE, FIXTURES, AFTER, cargo, environment, run, write, locked_subset

SKILLS = HERE.parent / "skills"


def rust_block(reference, marker):
    lines = (SKILLS / reference).read_text().splitlines()
    [source] = [body for _, _, _, body in blocks_of(lines) if marker in body]
    return source + "\n"


class Database(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "test.sqlite"
        self.writer, self.reader = [
            self.enterContext(closing(sqlite3.connect(path, timeout=0, isolation_level=None)))
            for _ in range(2)
        ]
        self.writer.execute("PRAGMA journal_mode=DELETE")

    def test_blocked_commit_preserves_one_pending_effect(self):
        self.writer.executescript("CREATE TABLE counter(n INTEGER); INSERT INTO counter VALUES (0)")
        self.reader.execute("BEGIN")
        self.assertEqual(self.reader.execute("SELECT n FROM counter").fetchone(), (0,))
        self.writer.executescript("BEGIN IMMEDIATE; UPDATE counter SET n=n+1")
        with self.assertRaises(sqlite3.OperationalError) as error:
            self.writer.execute("COMMIT")
        self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
        self.assertTrue(self.writer.in_transaction)
        self.assertEqual(self.writer.execute("SELECT n FROM counter").fetchone(), (1,))
        self.reader.execute("ROLLBACK")
        self.writer.execute("COMMIT")
        self.assertEqual(self.reader.execute("SELECT n FROM counter").fetchone(), (1,))

    def test_replay_after_lost_ack_uses_the_same_operation_id(self):
        self.writer.executescript("""
            CREATE TABLE outbox(id INTEGER PRIMARY KEY, amount INTEGER);
            CREATE TABLE ledger(id INTEGER PRIMARY KEY, amount INTEGER);
        """)
        for _ in range(2):
            self.writer.executescript("""
                BEGIN;
                INSERT INTO ledger VALUES(7, 25) ON CONFLICT(id) DO NOTHING;
                INSERT INTO outbox VALUES(7, 25) ON CONFLICT(id) DO NOTHING;
                COMMIT;
            """)
            # The caller cannot tell whether the first commit reached the database.
            self.assertEqual(self.reader.execute("SELECT sum(amount) FROM ledger").fetchone(), (25,))
            self.assertEqual(self.reader.execute("SELECT * FROM outbox").fetchall(), [(7, 25)])

    def test_cutover_rejects_a_stale_copy(self):
        for synchronized in (False, True):
            with self.subTest(synchronized=synchronized):
                self.writer.executescript("""
                    CREATE TABLE item(id INTEGER PRIMARY KEY, old TEXT, new TEXT);
                    INSERT INTO item(id, old) VALUES (1, 'a'), (2, 'b'), (3, 'c');
                """)
                if synchronized:
                    self.writer.executescript("""
                        CREATE TRIGGER mirror_insert AFTER INSERT ON item BEGIN
                          UPDATE item SET new=NEW.old WHERE id=NEW.id;
                        END;
                        CREATE TRIGGER mirror_update AFTER UPDATE OF old ON item BEGIN
                          UPDATE item SET new=NEW.old WHERE id=NEW.id;
                        END;
                    """)
                self.writer.execute("UPDATE item SET new=old WHERE id<=2")
                self.reader.executescript("""
                    UPDATE item SET old='changed' WHERE id=1;
                    DELETE FROM item WHERE id=2;
                    INSERT INTO item(id, old) VALUES(0, 'added');
                """)
                for _ in range(2):
                    self.writer.execute("UPDATE item SET new=old WHERE id>2 AND new IS NULL")
                mismatches = self.writer.execute("SELECT id FROM item WHERE old IS NOT new ORDER BY id").fetchall()
                self.assertEqual(mismatches, [] if synchronized else [(0,), (1,)])
                if synchronized:
                    self.assertEqual(self.reader.execute("SELECT id, new FROM item ORDER BY id").fetchall(),
                                     [(0, "added"), (1, "changed"), (3, "c")])
                self.writer.execute("DROP TABLE item")


class PublishedExamples(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_manual_release_requires_a_tag(self):
        text = (SKILLS / "rust-crate-release/references/trusted-publishing.md").read_text()
        [guard] = re.findall(r'(?ms)^ +if .*?\$GITHUB_REF".*?^ +fi$', text)
        for ref, version, valid in (("tags/v1.2.3", "1.2.3", True), ("heads/v1.2.3", "1.2.3", False),
                                    ("heads/1.2.3", "1.2.3", False), ("tags/v1.2.4", "1.2.3", False),
                                    ("tags/v", "", False)):
            env = dict(environment(self.root), GITHUB_REF="refs/" + ref, version=version)
            run(["bash", "-eu", "-c", guard], self.root, env=env, error=None if valid else "expected the release tag")

    def test_panic_and_arithmetic_profiles(self):
        cases = [
            ("rust-error-handling/references/main-and-logs.md", "struct Payload;", "panic=abort"),
            ("rust-discipline/references/ownership-and-concurrency-traps.md", "a.checked_div(b)",
             "overflow-checks=off"),
        ]
        # The native run gate covers the default unwind and checked profiles.
        for path, marker, flag in cases:
            with self.subTest(flag=flag):
                write(self.root, "probe.rs", rust_block(path, marker))
                run(["rustc", f"+{AFTER}", "--edition=2024", "-C", flag, "probe.rs", "-o", "probe"], self.root)
                run(["./probe"], self.root, timeout=10)

    def test_panic_hook_does_not_print_paths_or_payloads(self):
        source = rust_block("rust-panic-safety/references/panic-hook.md", "fn report_panic(")
        source += (FIXTURES / "panic-location.rs").read_text()
        path = self.root / "private_source.rs"
        path.write_text(source)
        run(["rustc", f"+{AFTER}", "--edition=2024", str(path), "-o", "hook"], self.root)
        result = run(["./hook"], self.root)
        self.assertEqual(result.stdout + result.stderr, "")

    def test_locked_rust_examples(self):
        packages = {"axum", "hyper", "hyper-util", "tokio", "tokio-util", "tracing-subscriber",
                    "jni", "log", "uniffi"}
        manifest = (HERE / "Cargo.toml").read_text().splitlines()
        deps = [line for line in manifest if line.partition(" = ")[0] in packages]
        self.assertEqual(len(deps), len(packages))
        write(self.root, "Cargo.toml", '[package]\nname="rust-skills-checks"\nversion="0.0.0"\n'
              'edition="2024"\npublish=false\n[dependencies]\n' + "\n".join(deps) + "\n")
        server = rust_block("rust-networking/references/stack-defaults.md", "struct ServerTasks")
        write(self.root, "tests/header.rs", server + (FIXTURES / "header-deadline.rs").read_text())
        install = rust_block("rust-observability/references/dispatcher-install.md", "registry().try_init()")
        write(self.root, "src/main.rs", install)
        tests = {
            "session": ("rust-panic-safety/references/boundary-patterns.md", "rejects_poisoned_session"),
            "shutdown": ("rust-async-internals/references/cancellation-and-shutdown.md", "shutdown_result"),
            "timer": ("rust-tdd/references/fault-injection.md", "peer_deadline"),
            "load": ("rust-jni/references/register-natives.md", "guarded_load_failure"),
            "status": ("rust-debugging/references/ffi-boundary.md", "unexpected_status"),
        }
        for target, (path, name) in tests.items():
            write(self.root, f"tests/{target}.rs", rust_block(path, f"fn {name}("))
        env = locked_subset(self.root)
        result = cargo(self.root, ["test", "--tests", "--locked", "--offline"], env=env)
        for name in [name for _, name in tests.values()] + ["delayed_first_poll_cannot_dispatch",
                                                           "first_header_budget_stops_at_dispatch"]:
            self.assertRegex(result.stdout, rf"test (?:tests::)?{name} \.\.\. ok\b")
        cargo(self.root, ["run", "--locked", "--offline"], env=env)


if __name__ == "__main__":
    unittest.main(verbosity=2)

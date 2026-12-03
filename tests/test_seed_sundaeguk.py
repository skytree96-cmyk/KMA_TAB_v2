from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from scripts.seed_sundaeguk import COMPANY, FACTORS, MANAGER, PARTICIPANTS, seed_company
from tap.account_reports import export_report_pdf, summarize_project
from tap.account_store import AccountStore, ConflictError, hash_password


class SundaegukSeedTests(unittest.TestCase):
    def setUp(self):
        self.fast_hash = patch("tap.account_store._SCRYPT_N", 16)
        self.fast_hash.start()
        self.addCleanup(self.fast_hash.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "seed.sqlite")
        now = datetime(2026, 9, 9, 0, 0, tzinfo=timezone.utc).timestamp()
        self.store = AccountStore("sqlite:///" + self.path, allow_sqlite_for_tests=True, clock=lambda: now)
        self.store.initialize()
        self.store.bootstrap_admin("seed.admin", hash_password("initial"))
        self.admin = self.store.change_password(self.store.login("seed.admin", "initial"), "initial", "changed")

    def snapshot(self):
        with closing(sqlite3.connect(self.path)) as conn:
            return list(conn.iterdump())

    def test_counts_full_paired_reports_scope_and_temporary_passwords(self):
        seeded = seed_company(self.store)
        self.assertTrue(seeded["created"])
        self.assertEqual((seeded["total"], seeded["pre_completed"], seeded["post_completed"], seeded["nonparticipants"]), (15, 5, 5, 10))
        project = next(p for p in self.store.list_projects(self.admin) if p["id"] == seeded["project_id"])
        results = self.store.project_results(self.admin, project["id"])
        summaries = summarize_project(project, results)
        self.assertEqual({row["factor_code"] for row in summaries}, set(FACTORS))
        self.assertTrue(all(row["paired_n"] == 5 and row["pre_mean"] is not None and row["post_mean"] is not None for row in summaries))
        self.assertTrue(export_report_pdf(self.store, self.admin, project).startswith(b"%PDF"))
        summary = self.store.dashboard_summary(self.admin)
        company = next(c for c in summary["company_participation"] if c["company_name"] == COMPANY)
        self.assertEqual((company["total"], company["participating"], company["pre_completed"], company["post_completed"]), (15, 5, 5, 5))
        initial = self.store.login(MANAGER, "kma")
        self.assertTrue(self.store.principal(initial)["must_change_password"])
        manager = self.store.change_password(initial, "kma", "testing")
        self.assertEqual([p["id"] for p in self.store.list_projects(manager)], [project["id"]])
        self.assertEqual(len(self.store.project_results(manager, project["id"])), 15)
        users = [u for u in self.store.list_users(self.admin) if u["role"] == "participant"]
        self.assertEqual({u["login_id"] for u in users}, set(PARTICIPANTS))
        self.assertTrue(all(u["must_change_password"] for u in users))

    def test_rerun_preserves_every_record_and_existing_sessions(self):
        with closing(sqlite3.connect(self.path)) as conn:
            before_sessions = conn.execute("SELECT * FROM tap_sessions").fetchall()
        first = seed_company(self.store)
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT * FROM tap_sessions").fetchall(), before_sessions)
        before = self.snapshot()
        second = seed_company(self.store)
        self.assertFalse(second["created"])
        self.assertEqual(first["project_id"], second["project_id"])
        self.assertEqual(before, self.snapshot())

    def test_foreign_company_or_login_collision_never_overwrites(self):
        company = self.store.create_company(self.admin, "기존 회사", "1234567890")
        self.store.create_user(self.admin, PARTICIPANTS[0], "기존 사용자", "participant", company["id"], "original")
        before = self.snapshot()
        with self.assertRaises(ConflictError):
            seed_company(self.store)
        self.assertEqual(before, self.snapshot())

    def test_same_name_unmarked_company_is_not_adopted(self):
        self.store.create_company(self.admin, COMPANY, "0000000001")
        before = self.snapshot()
        with self.assertRaises(ConflictError):
            seed_company(self.store)
        self.assertEqual(before, self.snapshot())

    def test_mid_seed_failure_rolls_back_company_users_sessions_and_answers(self):
        original = AccountStore.save_assessment
        calls = 0
        def fail_on_second(store, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("Injected validation failure")
            return original(store, *args, **kwargs)
        before = self.snapshot()
        with patch.object(AccountStore, "save_assessment", fail_on_second):
            with self.assertRaises(RuntimeError):
                seed_company(self.store)
        self.assertEqual(before, self.snapshot())


class SundaegukHeatmapFillTests(unittest.TestCase):
    """The fill runs with a later clock, as in production, to check the past windows still accept answers."""

    setUp = SundaegukSeedTests.setUp
    snapshot = SundaegukSeedTests.snapshot

    def later_store(self):
        later = datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc).timestamp()
        return AccountStore("sqlite:///" + self.path, allow_sqlite_for_tests=True, clock=lambda: later)

    def test_fill_reaches_five_per_department_and_shows_three_heatmap_rows(self):
        from scripts.seed_sundaeguk import fill_heatmap_answers
        from tap.account_insights import team_heatmap
        from tap.account_reports import summarize_by_team
        seeded = seed_company(self.store)
        store = self.later_store()
        admin = store.login("seed.admin", "changed")
        filled = fill_heatmap_answers(store)
        self.assertEqual(len(filled["filled"]), 10)
        self.assertEqual((filled["pre_completed"], filled["post_completed"], filled["nonparticipants"]), (15, 15, 0))
        project = next(p for p in store.list_projects(admin) if p["id"] == seeded["project_id"])
        results = store.project_results(admin, project["id"])
        grid = team_heatmap(summarize_by_team(project, results))
        self.assertEqual(sorted(row["team"] for row in grid["rows"]), ["고객서비스팀", "매장운영팀", "품질관리팀"])
        self.assertTrue(all(row["paired_n"] == 5 and all(cell["shown"] for cell in row["cells"]) for row in grid["rows"]))
        changes = {row["team"]: tuple(cell["change"] for cell in row["cells"]) for row in grid["rows"]}
        self.assertEqual(len(set(changes.values())), 3)
        self.assertTrue(export_report_pdf(store, admin, project).startswith(b"%PDF"))
        users = [u for u in store.list_users(admin) if u["role"] == "participant"]
        self.assertTrue(all(u["must_change_password"] for u in users))
        before = self.snapshot()
        self.assertEqual(fill_heatmap_answers(store)["filled"], [])
        self.assertEqual(before, self.snapshot())

    def test_fill_skips_people_with_any_answer_and_keeps_changed_passwords(self):
        from scripts.seed_sundaeguk import fill_heatmap_answers
        seed_company(self.store)
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("UPDATE tap_users SET must_change_password=0 WHERE login_id='sundae07'")
            assignment = conn.execute("SELECT a.id FROM tap_assignments a JOIN tap_users u ON u.id=a.user_id WHERE u.login_id='sundae08'").fetchone()[0]
            conn.execute("INSERT INTO tap_assessments(assignment_id,phase,payload_json,completed,completed_at,updated_at) VALUES (?,?,?,?,?,?)",
                         (assignment, "pre", '{"responses": {}}', 0, None, 0))
            conn.commit()
        filled = fill_heatmap_answers(self.later_store())["filled"]
        self.assertNotIn("sundae08", filled)
        self.assertIn("sundae07", filled)
        with closing(sqlite3.connect(self.path)) as conn:
            flags = dict(conn.execute("SELECT login_id,must_change_password FROM tap_users WHERE login_id IN ('sundae07','sundae09')").fetchall())
        self.assertEqual(flags, {"sundae07": 0, "sundae09": 1})

    def test_fill_without_the_fixture_changes_nothing(self):
        from scripts.seed_sundaeguk import fill_heatmap_answers
        before = self.snapshot()
        with self.assertRaises(ConflictError):
            fill_heatmap_answers(self.store)
        self.assertEqual(before, self.snapshot())


if __name__ == "__main__":
    unittest.main()

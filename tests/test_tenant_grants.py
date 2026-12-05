"""Tenant grant readback and recovery with a synthetic MariaDB privilege inventory."""
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core/lib"))
import tenant_grants as grants


class GrantTests(unittest.TestCase):
    def setUp(self):
        self.site = grants.GrantTenant("shop_a_db", "shop_a_u", "fixture", "shop_a", 1)
        self.account = "'shop_a_u'@'localhost'"
        self.legacy = "GRANT ALL PRIVILEGES ON `shop_a_db`.* TO " + self.account
        self.exact = r"GRANT ALL PRIVILEGES ON `shop\_a\_db`.* TO " + self.account
        self.usage = "GRANT USAGE ON *.* TO " + self.account
        self.rows = [self.usage, self.legacy]
        self.writes = []
        self.neighbors = "0"
        self.lock = mock.Mock()
        self.sites = [self.site]

    def database(self, client, sql):
        if sql.startswith("SHOW GRANTS"):
            return "\n".join(self.rows)
        if sql.startswith("SELECT COUNT(*)"):
            return self.neighbors
        if sql == self.exact:
            self.rows.append(sql)
        elif sql == self.legacy.replace("GRANT ", "REVOKE ", 1).replace(" TO ", " FROM "):
            self.rows.remove(self.legacy)
        else:
            self.fail("Unexpected database mutation")
        self.writes.append(sql)
        return ""

    def narrow(self, *, login=True):
        with mock.patch.object(grants, "_database_command", side_effect=self.database), \
                mock.patch.object(grants, "_registered_login", return_value=login):
            return grants.narrow_grant("mariadb", self.site, self.sites, self.lock)

    def test_replace_verified_grant_and_retry(self):
        self.assertEqual(self.narrow(), "narrowed")
        self.assertEqual(self.rows, [self.usage, self.exact])
        self.assertEqual(self.narrow(), "exact")
        self.assertEqual(len(self.writes), 2)
        self.assertEqual(self.narrow(login=False), "review")

    def test_resume_after_addition(self):
        self.rows.append(self.exact)
        self.assertEqual(self.narrow(), "narrowed")
        self.assertEqual(len(self.writes), 1)

    def test_preserve_ambiguous_account_dependency_or_authority(self):
        self.assertEqual(self.narrow(login=False), "review")
        self.neighbors = "1"
        self.assertEqual(self.narrow(), "review")
        self.neighbors = "0"
        neighbor = grants.GrantTenant("shopXa_db", "other_u", "", "other", 2)
        self.sites.append(neighbor)
        self.assertEqual(self.narrow(), "review")
        self.sites.remove(neighbor)
        self.rows.append("GRANT SELECT ON `reports`.* TO " + self.account)
        self.assertEqual(self.narrow(), "review")
        self.assertEqual(self.writes, [])

    def test_missing_exact_readback_preserves_legacy(self):
        def no_ack(client, sql):
            if sql == self.exact:
                return ""
            return self.database(client, sql)

        with mock.patch.object(grants, "_database_command", side_effect=no_ack), \
                mock.patch.object(grants, "_registered_login", return_value=True), \
                self.assertRaisesRegex(RuntimeError, "before revocation"):
            grants.narrow_grant("mariadb", self.site, self.sites, self.lock)
        self.assertIn(self.legacy, self.rows)
        self.assertEqual(self.writes, [])

    def test_escape_database_pattern_separately_from_identifier_delimiters(self):
        self.assertEqual(grants.schema_scope("site_50%"), r"`site\_50\%`.*")
        self.assertEqual(grants.schema_scope(r"old\site`1"), r"`old\\site``1`.*")

    def test_failed_login_on_exact_account_preserves_credentials(self):
        with mock.patch.object(grants, "_database_command", side_effect=["1", self.exact]) as command, \
                mock.patch.object(grants, "_registered_login", return_value=False), \
                mock.patch("sys.stderr") as report:
            self.assertEqual(grants.reconcile_grants("mariadb", self.sites, self.lock), 0)
        self.assertEqual(command.call_count, 2)
        self.assertIn("requires review", str(report.write.call_args_list))

    def test_partial_creation_reuses_authenticated_account(self):
        with mock.patch.object(grants, "_database_command", side_effect=["1", self.usage, "", self.exact]) as command, \
                mock.patch.object(grants, "_registered_login", return_value=True) as login:
            self.assertEqual(grants.reconcile_grants("mariadb", self.sites, self.lock), 1)
        sql = command.call_args_list[2].args[1]
        self.assertIn(self.exact, sql)
        self.assertNotIn("ALTER USER", sql)
        self.assertNotIn("IDENTIFIED BY", sql)
        self.assertEqual(login.call_args_list, [mock.call("mariadb", self.site, select_database=False),
                                                mock.call("mariadb", self.site)])

    def test_created_grant_requires_schema_login(self):
        with mock.patch.object(grants, "_database_command", side_effect=["0", "", self.exact]), \
                mock.patch.object(grants, "_registered_login", return_value=False), \
                self.assertRaisesRegex(RuntimeError, "login"):
            grants.reconcile_grants("mariadb", self.sites, self.lock)

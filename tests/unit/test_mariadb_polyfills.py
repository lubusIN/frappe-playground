"""Verify the MariaDB -> SQLite translation against real ERPNext query shapes.

Every query below is taken from erpnext version-16. They are executed against a
real in-memory SQLite database, so a translation that produces syntactically
valid but unexecutable SQL still fails.
"""

import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "runtime", "python"))

from mariadb_polyfills import attach_mariadb_functions, rewrite_sql_for_sqlite  # noqa: E402


class MariaDBPolyfillsTest(unittest.TestCase):
    def setUp(self):
        self.conn = attach_mariadb_functions(sqlite3.connect(":memory:"))
        self.conn.execute(
            "create table erpnext_dummy (posting_date text, posting_time text, due_date text, "
            "transaction_date text, delivery_date text, last_login text, "
            "first_responded_on text, response_by text, qty int, name text)"
        )
        self.conn.execute(
            "insert into erpnext_dummy values ('2027-04-10','14:00:00','2027-05-01','2027-03-01',"
            "'2027-04-20','2027-08-01 09:00:00','2027-03-01 08:00:00',"
            "'2027-03-01 10:00:00', 10, 'TEST_DOC')"
        )

    def tearDown(self):
        self.conn.close()

    def run_sql(self, sql):
        return self.conn.execute(rewrite_sql_for_sqlite(sql)).fetchone()

    # ── queries lifted from erpnext version-16 ──────────────────────────

    def test_datediff_between_columns(self):
        # supplier_scorecard_variable.py
        row = self.run_sql("select SUM(DATEDIFF(delivery_date, posting_date) * qty) from erpnext_dummy")
        self.assertEqual(row[0], 100)

    def test_datediff_against_current_date(self):
        # sales_order_analysis.py
        self.assertIsNotNone(self.run_sql("select DATEDIFF(CURRENT_DATE, delivery_date) from erpnext_dummy"))

    def test_date_sub_with_curdate_interval(self):
        # company.py: transaction_date > date_sub(curdate(), interval 1 year)
        row = self.run_sql(
            "select name from erpnext_dummy where transaction_date > date_sub(curdate(), interval 1 year)"
        )
        self.assertEqual(row[0], "TEST_DOC")

    def test_date_sub_with_now_interval(self):
        # activity.py: last_login > date_sub(now(), interval 2 day)
        self.conn.execute("update erpnext_dummy set last_login = datetime('now')")
        row = self.run_sql("select name from erpnext_dummy where last_login > date_sub(now(), interval 2 day)")
        self.assertEqual(row[0], "TEST_DOC")

    def test_date_add_negative_interval(self):
        # project_update.py: DATE_ADD(CURRENT_DATE, INTERVAL -1 DAY)
        self.conn.execute("update erpnext_dummy set posting_date = date('now', '-1 day')")
        row = self.run_sql(
            "select name from erpnext_dummy where posting_date = DATE_ADD(CURRENT_DATE, INTERVAL -1 DAY)"
        )
        self.assertEqual(row[0], "TEST_DOC", "date arithmetic must stay comparable to a DATE column")

    def test_date_add_preserves_mysql_return_type(self):
        # MySQL returns a DATE for a DATE input and a DATETIME for a DATETIME
        # input. SQLite's datetime() always returns a datetime, which silently
        # breaks equality against date-only columns.
        self.assertEqual(
            self.run_sql("select DATE_ADD('2027-04-10', INTERVAL 1 DAY)")[0], "2027-04-11"
        )
        self.assertEqual(
            self.run_sql("select DATE_ADD('2027-04-10 14:00:00', INTERVAL 1 DAY)")[0],
            "2027-04-11 14:00:00",
        )

    def test_month_arithmetic_clamps_to_valid_day(self):
        # MySQL clamps 31 Jan + 1 month to 28/29 Feb rather than overflowing.
        self.assertEqual(
            self.run_sql("select DATE_ADD('2027-01-31', INTERVAL 1 MONTH)")[0], "2027-02-28"
        )

    def test_bind_parameter_is_not_duplicated(self):
        # Duplicating the value expression would double a bind parameter and
        # desynchronise the argument list.
        translated = rewrite_sql_for_sqlite("select DATE_ADD(%s, INTERVAL 1 DAY)")
        self.assertEqual(translated.count("%s"), 1)

    def test_date_add_month(self):
        # set_valid_till_date_in_supplier_quotation.py
        row = self.run_sql("select DATE_ADD(transaction_date , INTERVAL 1 MONTH) from erpnext_dummy")
        self.assertTrue(row[0].startswith("2027-04-01"))

    def test_timestampdiff_bare_unit_keyword(self):
        # update_response_by_variance.py — MySQL passes the unit unquoted.
        row = self.run_sql(
            "select timestampdiff(Second, first_responded_on, response_by) from erpnext_dummy"
        )
        self.assertEqual(row[0], 7200)

    def test_date_format(self):
        # update_posting_datetime_and_dropped_indexes.py
        row = self.run_sql("select DATE_FORMAT(posting_date, '%Y-%m-%d %H:%i:%s') from erpnext_dummy")
        self.assertEqual(row[0], "2027-04-10 00:00:00")

    def test_nested_call_inside_date_add(self):
        row = self.run_sql(
            "select DATE_ADD(IFNULL(transaction_date, posting_date), INTERVAL 3 MONTH) from erpnext_dummy"
        )
        self.assertTrue(row[0].startswith("2027-06-01"))

    def test_if_becomes_iif(self):
        self.assertEqual(self.run_sql("select IF(qty > 3, 'many', 'few') from erpnext_dummy")[0], "many")

    def test_week_interval_is_scaled_to_days(self):
        row = self.run_sql("select DATE_ADD(posting_date, INTERVAL 2 WEEK) from erpnext_dummy")
        self.assertTrue(row[0].startswith("2027-04-24"))

    def test_on_duplicate_key_becomes_on_conflict(self):
        # update_total_qty_field.py
        translated = rewrite_sql_for_sqlite(
            "INSERT INTO erpnext_dummy (name) VALUES ('TEST_DOC_2') ON DUPLICATE KEY UPDATE name = VALUES(name)"
        )
        self.assertIn("ON CONFLICT DO UPDATE SET", translated)

    # ── sequence polyfill tests (nextval / setval) ──────────────────────

    def test_nextval_unquoted(self):
        # CRM Task autoname autoincrement executes SELECT nextval(crm_task_id_seq)
        first = self.run_sql("SELECT nextval(crm_task_id_seq)")[0]
        second = self.run_sql("SELECT nextval(crm_task_id_seq)")[0]
        self.assertEqual(first, 1)
        self.assertEqual(second, 2)

    def test_nextval_quoted_and_backticked(self):
        first = self.run_sql("SELECT nextval('custom_seq')")[0]
        second = self.run_sql("SELECT nextval(`custom_seq`)")[0]
        self.assertEqual(first, 1)
        self.assertEqual(second, 2)

    def test_setval_false(self):
        # setval with is_used=false means the nextval returns the set value
        set_res = self.run_sql("SELECT setval(order_seq, 50, false)")[0]
        self.assertEqual(set_res, 50)
        next_res = self.run_sql("SELECT nextval(order_seq)")[0]
        self.assertEqual(next_res, 50)

    def test_setval_true(self):
        # setval with is_used=true means nextval returns set value + 1
        set_res = self.run_sql("SELECT setval(`invoice_seq`, 100, true)")[0]
        self.assertEqual(set_res, 100)
        next_res = self.run_sql("SELECT nextval(`invoice_seq`)")[0]
        self.assertEqual(next_res, 101)

    def test_nextval_initializes_from_existing_table(self):
        self.conn.execute("CREATE TABLE \"tabLead\" (name INTEGER PRIMARY KEY, title TEXT)")
        self.conn.execute("INSERT INTO \"tabLead\" VALUES (10, 'Lead A'), (25, 'Lead B')")
        # sequence lead_id_seq should detect tabLead and start after 25
        first = self.run_sql("SELECT nextval(lead_id_seq)")[0]
        self.assertEqual(first, 26)
        second = self.run_sql("SELECT nextval(lead_id_seq)")[0]
        self.assertEqual(second, 27)

    # ── case-insensitive primary key collation tests ────────────────────

    def test_create_table_primary_key_uses_nocase(self):
        sql = "CREATE TABLE `tabCRM Lost Reason` (name TEXT PRIMARY KEY, description TEXT)"
        rewritten = rewrite_sql_for_sqlite(sql)
        self.assertIn("name TEXT COLLATE NOCASE PRIMARY KEY", rewritten)

    def test_nocase_primary_key_matches_case_insensitively(self):
        create_sql = rewrite_sql_for_sqlite(
            "CREATE TABLE `tabCRM Lost Reason` (name TEXT PRIMARY KEY, description TEXT)"
        )
        self.conn.execute(create_sql)
        self.conn.execute(
            "INSERT INTO `tabCRM Lost Reason` VALUES ('Budget Constraints', 'No budget available')"
        )
        row = self.run_sql(
            "SELECT name FROM `tabCRM Lost Reason` WHERE name = 'Budget constraints'"
        )
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "Budget Constraints")

    # ── string functions (CONCAT, CONCAT_WS, FIELD, LOCATE) ────────────

    def test_concat(self):
        row = self.run_sql("select CONCAT('Hello', ' ', 'World')")
        self.assertEqual(row[0], "Hello World")

    def test_concat_null_returns_null(self):
        row = self.run_sql("select CONCAT('Hello', NULL, 'World')")
        self.assertIsNone(row[0])

    def test_concat_nested_inside_if(self):
        # frappe_vault dashboard query pattern:
        # COALESCE(IF(condition, CONCAT(a, ' / ', b), b), 'Unfiled')
        row = self.run_sql(
            "select COALESCE(IF('parent' != '', CONCAT('parent', ' / ', 'sub'), 'sub'), 'Unfiled')"
        )
        self.assertEqual(row[0], "parent / sub")

    def test_concat_ws(self):
        row = self.run_sql("select CONCAT_WS(' : ', 'Actual Qty', 10, 'kg')")
        self.assertEqual(row[0], "Actual Qty : 10 : kg")

    def test_concat_ws_skips_null(self):
        row = self.run_sql("select CONCAT_WS(' ', 'First', NULL, 'Last')")
        self.assertEqual(row[0], "First Last")

    def test_concat_ws_null_separator(self):
        row = self.run_sql("select CONCAT_WS(NULL, 'First', 'Last')")
        self.assertIsNone(row[0])

    def test_field(self):
        row = self.run_sql("select FIELD('Medium', 'High', 'Medium', 'Low')")
        self.assertEqual(row[0], 2)
        row_ci = self.run_sql("select FIELD('medium', 'High', 'Medium', 'Low')")
        self.assertEqual(row_ci[0], 2)
        row_none = self.run_sql("select FIELD('Unknown', 'High', 'Medium', 'Low')")
        self.assertEqual(row_none[0], 0)
        row_null = self.run_sql("select FIELD(NULL, 'High', 'Medium', 'Low')")
        self.assertEqual(row_null[0], 0)

    def test_locate(self):
        row = self.run_sql("select LOCATE('bar', 'foobarbaz')")
        self.assertEqual(row[0], 4)
        row_pos = self.run_sql("select LOCATE('bar', 'foobarbarbaz', 5)")
        self.assertEqual(row_pos[0], 7)
        row_missing = self.run_sql("select LOCATE('xyz', 'foobarbaz')")
        self.assertEqual(row_missing[0], 0)
        row_null = self.run_sql("select LOCATE(NULL, 'foobarbaz')")
        self.assertIsNone(row_null[0])

    # ── things that must NOT be rewritten ───────────────────────────────

    def test_ifnull_is_left_alone(self):
        # SQLite supports IFNULL natively; rewriting it to IIF would be wrong.
        self.assertEqual(self.run_sql("select IFNULL(name, 'x') from erpnext_dummy")[0], "TEST_DOC")
        self.assertNotIn("IIF", rewrite_sql_for_sqlite("select IFNULL(a, b) from erpnext_dummy"))

    def test_group_concat_is_left_alone(self):
        self.assertIn("GROUP_CONCAT", rewrite_sql_for_sqlite("select GROUP_CONCAT(name) from erpnext_dummy"))

    def test_translation_is_idempotent(self):
        once = rewrite_sql_for_sqlite("select DATE_ADD(posting_date, INTERVAL 1 DAY) from erpnext_dummy")
        self.assertEqual(once, rewrite_sql_for_sqlite(once))

    # ── index hints ─────────────────────────────────────────────────────

    def test_force_index_is_stripped(self):
        # erpnext/accounts/report/financial_statements.py: query.force_index("posting_date_company_index")
        sql = "select name from erpnext_dummy FORCE INDEX (posting_date_company_index) where qty = 10"
        row = self.run_sql(sql)
        self.assertEqual(row[0], "TEST_DOC")
        self.assertNotIn("FORCE INDEX", rewrite_sql_for_sqlite(sql))

    def test_force_index_with_quotes_and_backticks(self):
        sql_backticks = "select name from erpnext_dummy FORCE INDEX (`posting_date_company_index`)"
        self.assertNotIn("FORCE INDEX", rewrite_sql_for_sqlite(sql_backticks))

        sql_quotes = 'select name from erpnext_dummy FORCE INDEX ("posting_date_company_index")'
        row = self.run_sql(sql_quotes)
        self.assertEqual(row[0], "TEST_DOC")
        self.assertNotIn("FORCE INDEX", rewrite_sql_for_sqlite(sql_quotes))

    def test_use_and_ignore_index_hints_stripped(self):
        sql_use = "select name from erpnext_dummy USE INDEX FOR JOIN (idx1) IGNORE INDEX FOR ORDER BY (idx2)"
        row = self.run_sql(sql_use)
        self.assertEqual(row[0], "TEST_DOC")
        self.assertNotIn("USE INDEX", rewrite_sql_for_sqlite(sql_use))
        self.assertNotIn("IGNORE INDEX", rewrite_sql_for_sqlite(sql_use))

    def test_key_hints_stripped(self):
        sql_key = "select name from erpnext_dummy FORCE KEY (idx_primary)"
        row = self.run_sql(sql_key)
        self.assertEqual(row[0], "TEST_DOC")
        self.assertNotIn("FORCE KEY", rewrite_sql_for_sqlite(sql_key))

    # ── date_format and json functions ─────────────────────────────────

    def test_date_format_function(self):
        # CRM dashboard: DateFormat(union_query.date, "%Y-%m-%d")
        row = self.conn.execute("SELECT DATE_FORMAT('2026-11-02 14:00:00', '%Y-%m-%d')").fetchone()
        self.assertEqual(row[0], "2026-11-02")

    def test_json_unquote_function(self):
        row = self.conn.execute('SELECT JSON_UNQUOTE(\'"hello world"\')').fetchone()
        self.assertEqual(row[0], "hello world")
        row_plain = self.conn.execute('SELECT JSON_UNQUOTE("hello")').fetchone()
        self.assertEqual(row_plain[0], "hello")

    def test_json_contains_function(self):
        row = self.conn.execute('SELECT JSON_CONTAINS(\'["x", "y"]\', \'"y"\')').fetchone()
        self.assertEqual(row[0], 1)
        row_missing = self.conn.execute('SELECT JSON_CONTAINS(\'["x", "y"]\', \'"z"\')').fetchone()
        self.assertEqual(row_missing[0], 0)

    def test_greatest_and_least_functions(self):
        self.assertEqual(self.conn.execute("SELECT GREATEST(1, 5, 3)").fetchone()[0], 5)
        self.assertEqual(self.conn.execute("SELECT GREATEST('2026-01-01', '2026-12-03')").fetchone()[0], "2026-12-03")
        self.assertIsNone(self.conn.execute("SELECT GREATEST(1, NULL, 3)").fetchone()[0])
        self.assertEqual(self.conn.execute("SELECT LEAST(1, 5, 3)").fetchone()[0], 1)
        self.assertIsNone(self.conn.execute("SELECT LEAST(1, NULL, 3)").fetchone()[0])
        self.assertEqual(self.conn.execute("SELECT GREATEST(2, '10'), LEAST(2, '10')").fetchone(), (10, 2))


if __name__ == "__main__":
    unittest.main(verbosity=2)

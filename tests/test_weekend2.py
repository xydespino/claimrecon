import os
import sqlite3
import tempfile
import unittest

from claimrecon.extract import validate
from claimrecon.generate import SCHEMA, luhn_digit
from claimrecon.offline import extract as offline_extract
from claimrecon.redact import Redactor, assert_clean, PHILeakError
from claimrecon.triage import triage

HN = "912345678" + luhn_digit("912345678")


class TestRedaction(unittest.TestCase):
    def test_tokens_and_restore(self):
        r = Redactor(["Chloe Patel"])
        out = r.redact(f"Chloe Patel {HN} 00001234 X003A")
        self.assertNotIn(HN, out)
        self.assertNotIn("Chloe", out)
        self.assertIn("00001234", out)  # accounting numbers are not PHI and must survive
        self.assertEqual(r.restore({"hn": "[HN_1]"}), {"hn": HN})

    def test_ocr_mangled_values_still_redacted(self):
        r = Redactor(["Chloe Patel"])
        out = r.redact("Chioe Patel 91234S6782")
        self.assertNotIn("Chioe", out)
        self.assertNotIn("91234S6782", out)

    def test_leak_check_blocks_call(self):
        with self.assertRaises(PHILeakError):
            assert_clean(f"text with {HN}", {HN})


class TestValidation(unittest.TestCase):
    CTX = {"health_numbers": {HN}, "fee_codes": {"X003A"}, "codes": {"PR"}, "providers": {}}

    def _stmt(self, **line):
        base = {"accounting_number": "00001234", "health_number": HN, "service_date": "2026-07-01",
                "fee_code": "X003A", "units": 1, "billed_cents": 8500, "paid_cents": 8500,
                "explanatory_code": ""}
        base.update(line)
        return {"statement_id": "NS1", "payment_date": "2026-08-15", "billing_number": "123456",
                "group_number": "G1", "total_paid_cents": 8500, "lines": [base]}

    def test_ocr_fixes(self):
        _, lines, status = validate(self._stmt(fee_code="XO03A", accounting_number="0OO01234"), self.CTX)
        self.assertEqual(lines[0]["fee_code"], "X003A")
        self.assertEqual(lines[0]["accounting_number"], "00001234")
        self.assertEqual(status, "OK")

    def test_health_number_snapped_to_known_patient(self):
        bad = HN[:4] + str((int(HN[4]) + 1) % 10) + HN[5:]
        _, lines, _ = validate(self._stmt(health_number=bad), self.CTX)
        self.assertEqual(lines[0]["health_number"], HN)
        self.assertIn("HN_CORRECTED", lines[0]["extraction_flags"])

    def test_control_total_mismatch(self):
        _, _, status = validate(self._stmt(paid_cents=7000), self.CTX)
        self.assertEqual(status, "TOTAL_MISMATCH")


class TestOfflineExtract(unittest.TestCase):
    def test_both_layouts(self):
        a = ("<statement_text>\nStatement #: NS1234567 Payee: Dr. X\nPayment Date: Sep 15, 2026 "
             "Provider No.: 308496 Group: G833\n00000960 [HN_1] [PT_1] Sep 20, 2026 X004A 1 $38.00 $38.00\n"
             "Total Paid This Statement: $38.00\n</statement_text>")
        b = ("<statement_text>\nSTMT NS7654321\nPaid to Dr. X (provider 308496, group G833) on 15/09/2026\n"
             "18/08/2026 [PT_1] [HN_1] 00001853 X013A 1 $69.00 $0.00 EL\n"
             "Total Paid This Statement: $0.00\n</statement_text>")
        ra, rb = offline_extract(a), offline_extract(b)
        self.assertEqual(ra["lines"][0]["service_date"], "2026-09-20")
        self.assertEqual(ra["payment_date"], "2026-09-15")
        self.assertEqual(rb["lines"][0]["explanatory_code"], "EL")
        self.assertEqual(rb["lines"][0]["paid_cents"], 0)


class FakeProvider:
    name, model = "fake", "fake"

    def __init__(self, reply):
        self.reply, self.prompts = reply, []

    def complete_json(self, task, system, prompt):
        self.prompts.append(prompt)
        return self.reply(prompt), "{}", 0, 0


def _mini_db(path):
    con = sqlite3.connect(path)
    with open(SCHEMA) as f:
        con.executescript(f.read())
    con.execute("INSERT INTO providers VALUES (1,'123456','G1','Dr A','FM')")
    con.execute(f"INSERT INTO patients VALUES (1,'{HN}','AB','Chloe','Patel','1980-01-01','F')")
    con.execute("INSERT INTO fee_schedule VALUES ('X003A','x',8500,0)")
    con.execute("INSERT INTO claims VALUES (1,'00001234',1,1,'OHIP','2026-07-01','2026-07-05',NULL)")
    con.execute("INSERT INTO claim_items VALUES (1,1,'X003A',1,'250',8500)")
    con.execute("INSERT INTO remittances (remit_id,payer,group_number,billing_number,payment_date,"
                "total_paid_cents,source_file,source_format) VALUES ('R1','OHIP','G1','123456','2026-08-15',8500,'f','FIXED_WIDTH')")
    # Payer keyed reference AND date wrong
    con.execute(f"INSERT INTO remittance_lines (line_id,remit_id,accounting_number,health_number,service_date,"
                f"fee_code,units,billed_cents,paid_cents) VALUES (7,'R1','00001243','{HN}','2026-07-02','X003A',1,8500,8500)")
    con.execute("INSERT INTO reconciliation_results (run_id,item_id,line_id,status,variance_cents,reason,"
                "resolved_by,confidence,needs_review) VALUES ('run_t',1,NULL,'MISSING',-8500,'not found','RULE',0.9,0)")
    con.execute("INSERT INTO reconciliation_results (run_id,item_id,line_id,status,variance_cents,reason,"
                "resolved_by,confidence,needs_review) VALUES ('run_t',NULL,7,'ORPHAN_PAYMENT',8500,'x','RULE',0.5,1)")
    con.commit()
    con.close()


class TestTriageGuardrails(unittest.TestCase):
    def _run(self, reply):
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "t.db")
            _mini_db(db)
            prov = FakeProvider(reply)
            run = triage("run_t", db_path=db, provider=prov)
            con = sqlite3.connect(db)
            rows = con.execute("SELECT item_id, line_id, status, needs_review, reason FROM reconciliation_results "
                               "WHERE run_id = ? ORDER BY item_id IS NULL, item_id", (run,)).fetchall()
            con.close()
            return rows, prov

    def test_good_link_resolves_and_consumes_orphan(self):
        rows, prov = self._run(lambda p: {"status": "MISMATCHED_REFERENCE", "matched_line_id": 7,
                                          "reason": "keying error", "suggested_action": "link", "confidence": 0.9})
        self.assertEqual(rows, [(1, 7, "MISMATCHED_REFERENCE", 0, "keying error")])  # orphan row gone
        self.assertNotIn(HN, prov.prompts[0])
        self.assertNotIn("Patel", prov.prompts[0])

    def test_hallucinated_line_is_rejected(self):
        rows, _ = self._run(lambda p: {"status": "MISMATCHED_REFERENCE", "matched_line_id": 999,
                                       "reason": "x", "suggested_action": "x", "confidence": 0.99})
        item = rows[0]
        self.assertEqual(item[2], "MISSING")
        self.assertEqual(item[3], 1)
        self.assertIn("not offered", item[4])

    def test_invalid_status_is_rejected(self):
        rows, _ = self._run(lambda p: {"status": "WRITE_OFF", "matched_line_id": None,
                                       "reason": "x", "suggested_action": "x", "confidence": 0.99})
        self.assertEqual(rows[0][3], 1)
        self.assertIn("invalid status", rows[0][4])

    def test_low_confidence_stays_in_review(self):
        rows, _ = self._run(lambda p: {"status": "MISMATCHED_REFERENCE", "matched_line_id": 7,
                                       "reason": "maybe", "suggested_action": "x", "confidence": 0.55})
        self.assertEqual(rows[0][3], 1)


if __name__ == "__main__":
    unittest.main()

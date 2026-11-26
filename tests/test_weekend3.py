import glob
import os
import sqlite3
import tempfile
import unittest

from claimrecon import export_powerbi
from claimrecon.digest import build_digest, mask_hn
from claimrecon.generate import SCHEMA, luhn_digit
from claimrecon.reconcile import reconcile

HN = "912345678" + luhn_digit("912345678")


def _db(path, with_remittance: bool):
    con = sqlite3.connect(path)
    with open(SCHEMA) as f:
        con.executescript(f.read())
    con.execute("INSERT INTO providers VALUES (1,'123456','G1','Dr A','FM')")
    con.execute(f"INSERT INTO patients VALUES (1,'{HN}','AB','Chloe','Patel','1980-01-01','F')")
    con.execute("INSERT INTO fee_schedule VALUES ('X003A','x',8500,0)")
    con.execute("INSERT INTO explanatory_codes VALUES ('RF','Referral needed','REJECTED','Add referral')")
    con.execute("INSERT INTO claims VALUES (1,'00001234',1,1,'OHIP','2026-07-01','2026-07-05',NULL)")
    con.execute("INSERT INTO claim_items VALUES (1,1,'X003A',1,'250',8500)")
    if with_remittance:
        con.execute("INSERT INTO remittances (remit_id,payer,group_number,billing_number,payment_date,"
                    "total_paid_cents,source_file,source_format) VALUES ('R1','OHIP','G1','123456','2026-08-15',0,'f','FIXED_WIDTH')")
        con.execute(f"INSERT INTO remittance_lines (remit_id,accounting_number,health_number,service_date,fee_code,"
                    f"units,billed_cents,paid_cents,explanatory_code) VALUES ('R1','00001234','{HN}','2026-07-01','X003A',1,8500,0,'RF')")
    con.commit()
    con.close()


class TestLateRemittance(unittest.TestCase):
    def test_unreceived_remittance_is_pending_not_missing(self):
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "t.db")
            _db(db, with_remittance=False)
            run = reconcile(db)
            con = sqlite3.connect(db)
            status, reason = con.execute("SELECT status, reason FROM reconciliation_results WHERE run_id=?",
                                         (run,)).fetchone()
            self.assertEqual(status, "PENDING")
            self.assertIn("not received", reason)


class TestDigest(unittest.TestCase):
    def test_digest_masks_identifiers_and_lists_rejection(self):
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "t.db")
            _db(db, with_remittance=True)
            run = reconcile(db)
            s = build_digest(run, db_path=db, out_dir=d, files_today={"ra_loaded": 1})
            self.assertEqual(s["worklist"]["Resubmit"], 1)
            for path in glob.glob(os.path.join(d, "digest_*")):
                with open(path) as f:
                    text = f.read()
                self.assertNotIn(HN, text)
                self.assertNotIn("Patel", text)
                self.assertIn(mask_hn(HN), text)

    def test_mask(self):
        self.assertEqual(mask_hn("9123456782"), "******782")


class TestPowerBIExport(unittest.TestCase):
    def test_export_has_no_patient_identifiers(self):
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "t.db")
            _db(db, with_remittance=True)
            reconcile(db)
            old = export_powerbi.OUT_DIR
            export_powerbi.OUT_DIR = os.path.join(d, "pbi")
            try:
                counts = export_powerbi.export(db)
            finally:
                export_powerbi.OUT_DIR = old
            self.assertEqual(counts["fact_reconciliation"], 1)
            for path in glob.glob(os.path.join(d, "pbi", "*.csv")):
                with open(path) as f:
                    text = f.read()
                self.assertNotIn(HN, text)
                self.assertNotIn("Patel", text)


if __name__ == "__main__":
    unittest.main()

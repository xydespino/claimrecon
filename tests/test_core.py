import os
import tempfile
import unittest

from claimrecon.ra_format import write_ra, parse_ra, RAFormatError
from claimrecon.reconcile import edit_distance, classify_single
from claimrecon.generate import luhn_digit, payment_date_for
from datetime import date

CODES = {"PR": ("Reduced", "REDUCED", "fix"), "RF": ("Referral", "REJECTED", "fix")}


class TestRAFormat(unittest.TestCase):
    def _detail(self, paid):
        return {"accounting_number": "00000001", "health_number": "9123456782", "version_code": "AB",
                "service_date": "20260701", "fee_code": "X003A", "units": 1,
                "billed_cents": 8500, "paid_cents": paid, "explanatory_code": ""}

    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "ra.txt")
            header = {"payer": "OHIP", "group_number": "G123", "billing_number": "123456",
                      "payment_date": "20260815", "remit_id": "123456260815"}
            write_ra(path, header, [self._detail(8500), self._detail(0)])
            ra = parse_ra(path)
            self.assertEqual(len(ra.details), 2)
            self.assertEqual(ra.trailer["total_paid_cents"], 8500)
            self.assertEqual(ra.details[0]["fee_code"], "X003A")

    def test_bad_control_total_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "ra.txt")
            write_ra(path, {"payer": "OHIP", "group_number": "G1", "billing_number": "1",
                            "payment_date": "20260815", "remit_id": "X"}, [self._detail(8500)])
            with open(path) as f:
                lines = f.read().splitlines()
            lines[-1] = lines[-1].replace("00000008500", "00000009999")  # tamper trailer total
            with open(path, "w") as f:
                f.write("\n".join(lines) + "\n")
            with self.assertRaises(RAFormatError):
                parse_ra(path)


class TestRules(unittest.TestCase):
    def test_transposition_costs_one(self):
        self.assertEqual(edit_distance("00001234", "00001324"), 1)

    def test_classify(self):
        item = {"billed_cents": 1000}
        self.assertEqual(classify_single(item, {"paid_cents": 1000, "explanatory_code": None}, CODES)[0], "PAID")
        self.assertEqual(classify_single(item, {"paid_cents": 800, "explanatory_code": "PR"}, CODES)[0], "REDUCED")
        self.assertEqual(classify_single(item, {"paid_cents": 0, "explanatory_code": "RF"}, CODES)[0], "REJECTED")
        self.assertEqual(classify_single(item, {"paid_cents": 700, "explanatory_code": None}, CODES)[0],
                         "UNEXPLAINED_UNDERPAYMENT")

    def test_payment_cycle_rolls_year(self):
        self.assertEqual(payment_date_for(date(2026, 12, 20)), date(2027, 1, 15))

    def test_luhn(self):
        self.assertEqual(luhn_digit("7992739871"), "3")


if __name__ == "__main__":
    unittest.main()

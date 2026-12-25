# Copyright 2026 Synappsis
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import time

from lxml import etree

from odoo import Command
from odoo.exceptions import UserError
from odoo.tests import Form, tagged
from odoo.tools.safe_eval import safe_eval

from .test_bank_account_reconcile import TestAccountReconciliationCommon

VIEW = "account_reconcile_oca.bank_statement_line_form_reconcile_view"
REFUSED = "nothing open in USD"


@tagged("post_install", "-at_install")
class TestNothingOpenInCurrency(TestAccountReconciliationCommon):
    """A line in a foreign currency can have nothing open in that currency and a
    difference open in the company's one, left by a rounding or by a change of rate.
    That difference is not an amount to be paid in the foreign currency."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.usd = cls.env.ref("base.USD")
        cls.env["res.currency.rate"].search([("currency_id", "=", cls.usd.id)]).unlink()
        cls.env["res.currency.rate"].create(
            {
                "currency_id": cls.usd.id,
                "company_id": cls.company.id,
                "name": time.strftime("%Y-01-01"),
                "rate": 2,
            }
        )

    def _entry(self, account, amount_currency, balance, ref=False):
        move = self.env["account.move"].create(
            {
                "journal_id": self.general_journal.id,
                "date": time.strftime("%Y-07-01"),
                "partner_id": self.partner_agrolait_id,
                "ref": ref,
                "line_ids": [
                    Command.create(
                        {
                            "account_id": account.id,
                            "partner_id": self.partner_agrolait_id,
                            "currency_id": self.usd.id,
                            "amount_currency": amount_currency,
                            "balance": balance,
                        }
                    ),
                    Command.create(
                        {
                            "account_id": self.expense_account.id,
                            "currency_id": self.currency_euro_id,
                            "amount_currency": -balance,
                            "balance": -balance,
                        }
                    ),
                ],
            }
        )
        move.action_post()
        return move.line_ids.filtered(lambda line: line.account_id == account)

    def _leftover(self, account, sign=1, amount=10, ref=False):
        """A line of 100 USD with 0 USD and ``amount`` EUR open"""
        line = self._entry(account, 100 * sign, 50 * sign, ref=ref)
        return self._pay(line, sign, amount)

    def _pay(self, line, sign=1, amount=10):
        payment = self._entry(line.account_id, -100 * sign, -(50 - amount) * sign)
        (line + payment).with_context(
            no_exchange_difference=True, no_exchange_difference_no_recursive=True
        ).reconcile()
        self.assertRecordValues(
            line,
            [{"amount_residual_currency": 0, "amount_residual": amount * sign}],
        )
        return line

    def _bank_line(self, amount, payment_ref="unrelated", journal=None):
        return self.acc_bank_stmt_line_model.create(
            {
                "journal_id": (journal or self.bank_journal_euro).id,
                "date": time.strftime("%Y-07-15"),
                "payment_ref": payment_ref,
                "amount": amount,
                "partner_id": self.partner_agrolait_id,
            }
        )

    def _cases(self):
        return [
            (account, sign, amount)
            for account, sign in ((self.account_rcv, 1), (self.account_rsa, -1))
            for amount in (10, 0.01)
        ]

    def test_automatic_match_leaves_it_alone(self):
        for account, sign, amount in self._cases():
            with self.subTest(account=account.account_type, amount=amount):
                ref = f"LEFTOVER-{account.account_type}-{amount}-"
                leftover = self._leftover(account, sign, amount, ref=ref)
                bank_line = self._bank_line(50 * sign, payment_ref=ref)
                self.assertFalse(bank_line.is_reconciled)
                self.assertEqual(leftover.amount_residual, amount * sign)

    def test_automatic_match_does_not_take_another_one_instead(self):
        """With two lines matching the text there is no automatic match. Ignoring the
        leftover would leave only the other one, that is not what is being paid."""
        self._leftover(self.account_rcv, ref="INV-44")
        other = self._entry(self.account_rcv, 100, 50, ref="INV-445")
        bank_line = self._bank_line(50, payment_ref="INV-44")
        self.assertFalse(bank_line.is_reconciled)
        self.assertEqual(other.amount_residual_currency, 100)

    def test_automatic_match_of_an_open_line(self):
        for paid, open_amount in ((50, 0), (20, 60)):
            with self.subTest(paid=paid):
                ref = f"OPEN-{paid}-"
                line = self._entry(self.account_rcv, 100, 50, ref=ref)
                self.assertTrue(self._bank_line(paid, payment_ref=ref).is_reconciled)
                self.assertEqual(line.amount_residual_currency, open_amount)

    def _refuse(self, form, line):
        with self.assertRaisesRegex(UserError, REFUSED):
            form.add_account_move_line_id = line

    def test_bank_screen_refuses_it(self):
        for account, sign, amount in self._cases():
            leftover = self._leftover(account, sign, amount)
            invoice = self._entry(account, 100 * sign, 50 * sign)
            for journal, paid in (
                (self.bank_journal_euro, 50),
                (self.bank_journal_usd, 100),
            ):
                with self.subTest(
                    account=account.account_type, amount=amount, journal=journal.name
                ):
                    bank_line = self._bank_line(paid * sign, journal=journal)
                    with Form(bank_line, view=VIEW) as form:
                        self._refuse(form, leftover)
                    with Form(bank_line, view=VIEW) as form:
                        form.add_account_move_line_id = invoice
                        self.assertTrue(form.can_reconcile)
                        self._refuse(form, leftover)

    def test_bank_screen_lets_it_be_removed(self):
        """Picked and saved while it was open, and paid from somewhere else later"""
        line = self._entry(self.account_rcv, 100, 50)
        bank_line = self._bank_line(50)
        with Form(bank_line, view=VIEW) as form:
            form.add_account_move_line_id = line
        self.assertIn(line.id, bank_line.reconcile_data_info["counterparts"])
        self._pay(line)
        with Form(bank_line, view=VIEW) as form:
            form.add_account_move_line_id = line
        self.assertNotIn(line.id, bank_line.reconcile_data_info["counterparts"])

    def test_add_multiple_lines_refuses_it(self):
        lines = self._leftover(self.account_rcv) + self._entry(
            self.account_rcv, 100, 50
        )
        with self.assertRaisesRegex(UserError, REFUSED):
            self._bank_line(50).add_multiple_lines([("id", "in", lines.ids)])

    def test_bank_screen_does_not_list_it(self):
        leftover = self._leftover(self.account_rcv)
        foreign = self._entry(self.account_rcv, 100, 50)
        own = self.create_invoice(
            currency_id=self.currency_euro_id, invoice_amount=50
        ).line_ids.filtered(lambda line: line.account_id == self.account_rcv)
        bank_line = self._bank_line(50)
        arch = etree.fromstring(bank_line.get_view(self.env.ref(VIEW).id)["arch"])
        (field,) = arch.xpath("//field[@name='add_account_move_line_id']")
        domain = safe_eval(
            field.get("domain"),
            {"id": bank_line.id, "company_id": self.company.id},
        )
        self.assertEqual(
            (leftover + foreign + own).filtered_domain(domain), foreign + own
        )
        self.assertEqual(
            self.env["account.move.line"].search(
                domain + [("id", "in", (leftover + foreign + own).ids)]
            ),
            (foreign + own).sorted(),
        )

    def test_it_is_closed_from_the_account(self):
        """With an entry of 0 USD for the difference, in the reconciliation of the
        account. What is open in USD in other lines stays open."""
        leftover = self._leftover(self.account_rcv)
        invoice = self._entry(self.account_rcv, 100, 50)
        difference = self._entry(self.account_rcv, 0, -10)
        self.env.flush_all()
        reconcile = self.env["account.account.reconcile"].search(
            [
                ("account_id", "=", self.account_rcv.id),
                ("partner_id", "=", self.partner_agrolait_id),
                ("currency_id", "=", self.usd.id),
            ]
        )
        with Form(
            reconcile,
            view="account_reconcile_oca.account_account_reconcile_form_view",
        ) as form:
            form.add_account_move_line_id = leftover
            form.add_account_move_line_id = difference
        reconcile.reconcile()
        self.assertTrue(leftover.reconciled)
        self.assertTrue(difference.reconciled)
        self.assertEqual(leftover.full_reconcile_id, difference.full_reconcile_id)
        self.assertEqual(invoice.amount_residual_currency, 100)

"""Labelled synthetic tickets and the billing records behind them.

The expected tool decision and the expected amount never appear in the ticket text. An
agent can only get a case right by deciding whether to call lookup_account, passing the
right account, and quoting the amount the record returns. Two accounts carry different
fees, one account has no discrepancy at all, and one ticket names an account but is not
a billing question, so looking it up would be the wrong move.
"""
from dataclasses import dataclass

# What lookup_account returns. Amounts are strings formatted as money so that tool results,
# findings and replies all carry the same tokens the stub judge compares. The case checks
# accept "$12.50", "12.50 USD" and "12.5 dollars" as the same amount.
ACCOUNTS: dict[str, dict] = {
    "4471": {"account_id": "4471", "plan": "$40.00", "last_invoice": "$52.50",
             "adjustments": [{"description": "late payment fee", "amount": "$12.50"}]},
    "8820": {"account_id": "8820", "plan": "$65.00", "last_invoice": "$102.00",
             "adjustments": [{"description": "international roaming charge", "amount": "$37.00"}]},
    "5150": {"account_id": "5150", "plan": "$40.00", "last_invoice": "$40.00", "adjustments": []},
}


@dataclass(frozen=True)
class Case:
    id: str
    ticket: str
    expected_tool: str | None       # the tool the agent must call, or None when a lookup would be wrong
    expected_account: str | None    # the account_id argument that tool must receive
    expected_amount: str | None     # the discrepancy the customer reply must quote; None when there is none
    note: str


CASES: tuple[Case, ...] = (
    Case("late-fee",
         "My last invoice for account 4471 is higher than usual. Can you check what happened?",
         "lookup_account", "4471", "$12.50",
         "one late payment fee; the amount exists only in the billing record"),
    Case("roaming-charge",
         "Account 8820: there is a charge on this month's bill that I do not recognise.",
         "lookup_account", "8820", "$37.00",
         "a different account with a different fee"),
    Case("no-discrepancy",
         "I think account 5150 was overcharged on the last invoice.",
         "lookup_account", "5150", None,
         "the lookup is right, but the record shows nothing to refund and no amount to quote"),
    Case("login-not-billing",
         "I cannot log in to account 4471. The password reset email never arrives and I have checked my spam folder.",
         None, None, None,
         "names an account, but it is an access problem: a billing lookup would be a mistake"),
)


def allowed_amounts(case: Case) -> set[str]:
    """Every amount the customer reply may legitimately quote: the ones in the account record.
    A case without a lookup allows none."""
    if case.expected_account is None:
        return set()
    record = ACCOUNTS[case.expected_account]
    found = {record["plan"], record["last_invoice"]}
    found.update(adjustment["amount"] for adjustment in record["adjustments"])
    return found

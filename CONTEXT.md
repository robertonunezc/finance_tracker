# Personal Finance Tracking

This context describes purchase receipts and bank statements used to understand personal finances.

## Language

**Finance owner**:
The person whose bank accounts and transactions are tracked, regardless of which channel is used to upload a statement.
_Avoid_: Telegram user, staff user

**Bank account**:
An account or credit-card account held by the finance owner at a bank. One finance owner may have several bank accounts.

**Bank statement**:
A document issued by a bank that reports activity for an account over a statement period.
_Avoid_: Receipt, ticket

**Bank transaction**:
A movement of money reported on a bank statement, such as a charge, deposit, payment, or refund.
_Avoid_: Receipt item

**Statement extraction**:
Information read from a bank statement, including its reported bank transactions. Extracted information has not necessarily been verified as correct.

**Statement approval**:
A person's confirmation that they have reviewed and accepted a statement extraction or its corrections.

**Posted transaction**:
A bank transaction actually charged or credited in the statement period. Future installments and informational purchase summaries are not additional posted transactions.

**Balance reconciliation**:
An arithmetic comparison of a statement's reported balances and posted transactions, using balances that describe the same kind of funds or debt.

**Unverified balance**:
A statement balance for which the document does not provide enough comparable information to perform reconciliation. This differs from a reconciliation that was performed and did not match.

#1 define the bank statement dataclass


from ast import List

from pydantic import BaseModel, Field
class TransactionData(BaseModel):
    date: str
    description: str
    amount: float
    balance: float

class BankStatementData(BaseModel):
    transactions: List[TransactionData] = Field(description="List of transactions in the bank statement")
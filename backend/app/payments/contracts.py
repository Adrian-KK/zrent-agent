"""Public API contract for simulation payments."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from app.business.contracts import StrictModel


AccountAddress = Annotated[str, StringConstraints(pattern=r"^[1-9A-HJ-NP-Za-km-z]{50}$")]
ResourceId = Annotated[str, StringConstraints(min_length=1, max_length=128)]
TransactionHash = Annotated[str, StringConstraints(pattern=r"^[0-9a-fA-F]{64}$")]
PaymentStatus = Literal["pending", "confirmed", "failed", "cancelled"]


class CreatePaymentBody(StrictModel):
    roomId: ResourceId
    leaseId: ResourceId | None = None
    requestId: ResourceId
    amountCcd: Decimal | None = Field(default=None, gt=0)
    recipient: AccountAddress | None = None


class ReportTransactionBody(StrictModel):
    transactionHash: TransactionHash
    payerAddress: AccountAddress


class Payment(StrictModel):
    paymentId: str
    roomId: str
    leaseId: str
    requestId: str
    billingMonth: str
    amountCcd: str
    amountMicroCcd: int
    recipient: str
    memo: str
    status: PaymentStatus
    transactionHash: str | None
    explorerUrl: str | None
    failureCode: str | None
    createdAt: datetime
    confirmedAt: datetime | None
    network: Literal["testnet"] = "testnet"
    simulation: Literal[True] = True


class PaymentList(StrictModel):
    items: list[Payment]

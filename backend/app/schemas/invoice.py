import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from decimal import Decimal

from pydantic import BaseModel, Field, field_validator, model_validator


class LineItem(BaseModel):
    """A charge for ``POST /billing``: a tariff ``service_id`` or a free-text description with an amount."""
    description: Optional[str] = None
    amount: Decimal = Decimal("0")          # legacy: the unit rate when ``rate`` is not given
    service_id: Optional[uuid.UUID] = None
    qty: Decimal = Field(default=Decimal("1"), gt=0)
    rate: Optional[Decimal] = Field(default=None, ge=0)
    gst_rate: Optional[Decimal] = Field(default=None, ge=0, le=100)  # ignored when service_id is given
    hsn_sac: Optional[str] = Field(default=None, max_length=20)

    @model_validator(mode="after")
    def _described(self):
        if self.service_id is None and not (self.description or "").strip():
            raise ValueError("A line needs a service_id or a description")
        if self.amount < 0:
            raise ValueError("amount cannot be negative")
        return self


class PharmacyLineItem(BaseModel):
    dispense_item_id: Optional[uuid.UUID] = None
    name: str
    mfr: str = ""
    batch: str = ""
    expiry: str = ""        # "MM/YYYY" free-text
    qty: float = 1
    mrp: float = 0.0
    gst_pct: float = 0.0   # percentage e.g. 5 or 12
    dis_pct: float = 0.0   # discount percentage
    total: float = 0.0     # computed on frontend, stored as-is


class PharmacyBillCreate(BaseModel):
    line_items: List[PharmacyLineItem]
    discount: float = 0.0
    payment_method: str = "cash"   # cash | online

    @field_validator("payment_method")
    @classmethod
    def validate_payment_method(cls, v: str) -> str:
        if v not in ("cash", "online"):
            raise ValueError("payment_method must be 'cash' or 'online'")
        return v


class InvoiceCreate(BaseModel):
    visit_id: uuid.UUID
    line_items: Optional[List[LineItem]] = None
    discount: float = 0.0
    tax: float = 0.0


class InvoicePayment(BaseModel):
    payment_method: str  # cash | upi | card | insurance | razorpay
    amount: Optional[float] = None
    transaction_reference: Optional[str] = None


class PaymentRead(BaseModel):
    id: uuid.UUID
    invoice_id: uuid.UUID
    amount: float
    payment_method: str
    status: str
    transaction_reference: Optional[str] = None
    gateway: Optional[str] = None
    paid_at: datetime

    model_config = {"from_attributes": True}


class RefundCreate(BaseModel):
    amount: Optional[float] = None
    reason: str


class InvoiceRead(BaseModel):
    id: uuid.UUID
    visit_id: uuid.UUID
    line_items: Optional[List[Dict[str, Any]]] = None
    subtotal: float
    discount: float
    tax: float
    total: float
    paid_amount: float = 0.0
    balance: float = 0.0
    payment_method: Optional[str] = None
    status: str
    source: Optional[str] = None
    pharmacy_queue_id: Optional[uuid.UUID] = None
    pharmacy_dispense_id: Optional[uuid.UUID] = None
    paid_at: Optional[datetime] = None
    razorpay_order_id: Optional[str] = None
    razorpay_payment_id: Optional[str] = None
    receipt_number: Optional[str] = None
    created_at: datetime

    model_config = {"from_attributes": True}


class InvoiceLineRead(BaseModel):
    id: uuid.UUID
    invoice_id: uuid.UUID
    line_no: int
    source: str
    source_ref: Optional[str] = None
    service_id: Optional[uuid.UUID] = None
    description: str
    hsn_sac: Optional[str] = None
    qty: Decimal
    rate: Decimal
    discount: Decimal
    taxable_value: Decimal
    gst_rate: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    total: Decimal
    tax_inclusive: bool
    details: Optional[Dict[str, Any]] = None

    model_config = {"from_attributes": True}


class GstSummaryRow(BaseModel):
    gst_rate: Decimal
    taxable_value: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal


class StatementInvoice(BaseModel):
    id: uuid.UUID
    source: Optional[str] = None
    status: str
    receipt_number: Optional[str] = None
    total: Decimal
    paid_amount: Decimal
    balance: Decimal
    lines: List[InvoiceLineRead]


class VisitStatement(BaseModel):
    """A-14: every live charge of a visit (consolidated bill + pharmacy invoices)."""
    visit_id: uuid.UUID
    invoices: List[StatementInvoice]
    subtotal: Decimal
    discount: Decimal
    tax: Decimal
    total: Decimal
    paid_amount: Decimal
    balance: Decimal
    gst_summary: List[GstSummaryRow]

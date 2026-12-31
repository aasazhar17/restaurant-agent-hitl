"""Pydantic request/response schemas for AAS Restaurant API."""
from typing import Any, List, Optional
from pydantic import BaseModel, Field


class ItemInput(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    qty: int = Field(..., gt=0, le=100)


class OrderCreateRequest(BaseModel):
    thread_id: str = Field(..., min_length=1, max_length=120)
    items: List[ItemInput]
    order_type: str = "TAKEAWAY"
    table_number: Optional[str] = None
    idempotency_key: Optional[str] = None


class ChatRequest(BaseModel):
    thread_id: str = Field(..., min_length=1, max_length=120)
    message: str = Field(..., min_length=1, max_length=2000)


class ApproveRequest(BaseModel):
    order_id: int = Field(..., gt=0)
    decision: str
    note: Optional[str] = ""


class PartialApproveRequest(BaseModel):
    order_id: int = Field(..., gt=0)
    approved_items: List[str]
    note: Optional[str] = ""


class GenericApprovalDecisionRequest(BaseModel):
    decision: str
    remarks: Optional[str] = ""


class DeliverRequest(BaseModel):
    order_id: int = Field(..., gt=0)


class CancelRequest(BaseModel):
    order_id: int = Field(..., gt=0)
    reason: Optional[str] = ""
    thread_id: Optional[str] = None


class KitchenStatusRequest(BaseModel):
    status: str
    note: Optional[str] = ""


class DelayReportRequest(BaseModel):
    delay_minutes: int = Field(..., ge=0, le=240)
    reason: str = Field(..., min_length=1, max_length=300)


class DiscountRequest(BaseModel):
    order_id: int = Field(..., gt=0)
    discount_amount: float = Field(..., ge=0)
    reason: str = Field(..., min_length=1, max_length=300)


class TableAssignRequest(BaseModel):
    order_id: int = Field(..., gt=0)
    table_number: str = Field(..., min_length=1, max_length=20)


class ReservationRequest(BaseModel):
    table_number: str = Field(..., min_length=1, max_length=20)
    customer_name: str = Field(..., min_length=1, max_length=100)
    party_size: int = Field(..., gt=0, le=20)
    reserved_for_time: str = Field(..., min_length=1, max_length=100)
    phone: Optional[str] = ""


class SandboxPaymentRequest(BaseModel):
    order_id: int = Field(..., gt=0)
    thread_id: Optional[str] = None
    method: str = "SANDBOX_CARD"
    idempotency_key: Optional[str] = None
    simulate_outcome: str = "SUCCESS"  # SUCCESS | FAIL | TIMEOUT


class ReconcilePaymentRequest(BaseModel):
    final_status: str  # PAID | PAYMENT_FAILED
    utr_ref: Optional[str] = None


class UpiDirectRequest(BaseModel):
    order_id: int = Field(..., gt=0)
    thread_id: Optional[str] = None
    idempotency_key: Optional[str] = None


class UpiUtrRequest(BaseModel):
    payment_id: int = Field(..., gt=0)
    utr_ref: str = Field(..., min_length=8, max_length=24)
    thread_id: Optional[str] = None


class CashPaymentRequest(BaseModel):
    order_id: int = Field(..., gt=0)
    thread_id: Optional[str] = None


class RazorpayOrderRequest(BaseModel):
    order_id: int = Field(..., gt=0)
    thread_id: Optional[str] = None


class RazorpayVerifyRequest(BaseModel):
    razorpay_order_id: str = Field(..., min_length=4, max_length=100)
    razorpay_payment_id: str = Field(..., min_length=4, max_length=100)
    razorpay_signature: str = Field(..., min_length=10, max_length=200)


class RefundRequest(BaseModel):
    order_id: int = Field(..., gt=0)
    amount: float = Field(..., gt=0)
    reason: str = Field(..., min_length=2, max_length=500)
    thread_id: Optional[str] = None
    complaint_id: Optional[int] = None
    idempotency_key: Optional[str] = None


class RefundDecisionRequest(BaseModel):
    decision: str  # approve | reject
    remarks: Optional[str] = ""
    simulate_outcome: str = "SUCCESS"  # SUCCESS | FAIL


class ComplaintCreateRequest(BaseModel):
    thread_id: str = Field(..., min_length=1, max_length=120)
    order_id: Optional[int] = None
    description: str = Field(..., min_length=3, max_length=1000)
    affected_item: Optional[str] = ""
    affected_qty: Optional[int] = 0
    requested_resolution: Optional[str] = ""
    category: Optional[str] = None
    quarantine_batch: Optional[bool] = False


class ComplaintResolveRequest(BaseModel):
    decision: str  # PARTIAL_REFUND | FULL_REFUND | REPLACEMENT | APOLOGY | REJECT
    resolution_note: Optional[str] = ""
    refund_amount: Optional[float] = None


class WasteRequest(BaseModel):
    item_id: int = Field(..., gt=0)
    qty: int = Field(..., gt=0)
    reason: str = Field(..., min_length=2, max_length=300)
    deduct_from_stock: bool = True


class StockAdjustmentRequest(BaseModel):
    item_id: int = Field(..., gt=0)
    delta_qty: int
    reason: str = Field(..., min_length=2, max_length=300)


class QuarantineRequest(BaseModel):
    quarantined: bool
    reason: str = Field(..., min_length=2, max_length=300)


class IngredientAvailabilityRequest(BaseModel):
    is_available: bool
    reason: Optional[str] = ""


class MenuCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    price: float = Field(..., gt=0)
    cost_price: float = Field(0, ge=0)
    available_qty: int = Field(0, ge=0)
    reorder_level: int = Field(5, ge=0)
    prep_time_min: int = Field(15, gt=0)
    category: str = "Main"
    description: str = ""
    is_active: bool = True


class MenuUpdateRequest(BaseModel):
    price: Optional[float] = Field(None, gt=0)
    cost_price: Optional[float] = Field(None, ge=0)
    reorder_level: Optional[int] = Field(None, ge=0)
    prep_time_min: Optional[int] = Field(None, gt=0)
    category: Optional[str] = None
    description: Optional[str] = None
    is_active: Optional[bool] = None


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=60)
    password: str = Field(..., min_length=1, max_length=120)


class SettingUpdateRequest(BaseModel):
    value: Any


class OrderStatusResponse(BaseModel):
    order_id: int
    status: str
    items: List[dict]
    manager_note: Optional[str]

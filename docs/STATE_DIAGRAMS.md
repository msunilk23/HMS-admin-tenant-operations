# OPD State Diagrams

## Visit lifecycle

```mermaid
stateDiagram-v2
    [*] --> REGISTERED
    REGISTERED --> WAITING_FOR_NURSE
    WAITING_FOR_NURSE --> IN_PRE_VITAL
    IN_PRE_VITAL --> WAITING_FOR_DOCTOR
    WAITING_FOR_DOCTOR --> IN_CONSULTATION
    IN_CONSULTATION --> CONSULTATION_COMPLETED
    CONSULTATION_COMPLETED --> CLOSED
    REGISTERED --> CANCELLED
    WAITING_FOR_NURSE --> CANCELLED
    IN_PRE_VITAL --> CANCELLED
    IN_CONSULTATION --> CANCELLED
```

## Appointment status (A-07)

Every change is recorded in `appointment_status_history` (from, to, actor, reason, at).
`held` is reserved for the hold → confirm flow (A-11); nothing creates it yet.

```mermaid
stateDiagram-v2
    [*] --> held: hold (A-11)
    [*] --> scheduled: book
    held --> scheduled: confirm (A-11)
    held --> cancelled: hold expired / released (A-11)
    scheduled --> confirmed
    confirmed --> scheduled: reschedule
    scheduled --> checked_in: check-in
    confirmed --> checked_in: check-in
    scheduled --> cancelled: cancel
    confirmed --> cancelled: cancel
    checked_in --> cancelled: cancel
    scheduled --> no_show
    confirmed --> no_show
    checked_in --> completed
```

## Independent workflows

```mermaid
flowchart LR
    V[Visit] --> P[Prescription]
    P --> PQ[Pharmacy queue]
    V --> L[Lab order]
    V --> I[Invoice]
    I --> PAY[Payment records]
    V --> F[Feedback]
    V --> T[TAT timestamps]
```

Pharmacy, lab, billing, feedback, and TAT state never replace the canonical Visit status. Completed clinical documentation requires controlled amendment. Payment webhooks are signature-verified and idempotent. Feedback is unique per visit.

---

## Pharmacy fulfillment state

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> CALLED
    CALLED --> DISPENSING
    DISPENSING --> DISPENSED
    DISPENSING --> PARTIALLY_DISPENSED
    DISPENSING --> OUTSIDE_PURCHASE
    PENDING --> CANCELLED
    CALLED --> CANCELLED
```

`OUT_OF_STOCK` may be retained as an operational stock condition/status where the existing implementation requires it, but it must not invalidate the doctor's prescription. A zero-stock item may result in `OUTSIDE_PURCHASE` or partial fulfillment while the original prescription remains unchanged.

Stock deduction occurs only for quantities actually dispensed.

---

## Outbox event state (A-03)

Every business event is written to the tenant table `outbox_events` by `emit_event()` in the same
transaction as the change; a rolled-back change leaves no event. The worker (A-04) moves rows through:

```mermaid
stateDiagram-v2
    [*] --> pending: emit_event() + COMMIT
    pending --> processing: worker claims (FOR UPDATE SKIP LOCKED)
    processing --> done: handler succeeded
    processing --> pending: handler failed, attempts < N (available_at pushed back)
    processing --> processing: lease expired, another worker reclaims (attempts + 1)
    processing --> dead: handler failed, attempts = N (last_error kept)
```

Worker rules (A-04, `app/worker/`): a claim sets `attempts + 1` and a lease (`available_at = now() +
OUTBOX_LEASE_SECONDS`), so a crashed worker's events are picked up again after the lease. Results are
recorded only if the row is still `processing` with the same `attempts`, so a worker that lost its lease
cannot overwrite the new owner's result. Retry delay is `OUTBOX_BACKOFF_BASE_SECONDS · 2^(attempts−1)`,
capped at `OUTBOX_BACKOFF_MAX_SECONDS`; `dead` after `OUTBOX_MAX_ATTEMPTS`. Events with no registered
handler go straight to `done`.

Events emitted today (payload = IDs and non-sensitive fields only; names, phone numbers, e-mail,
Aadhaar and UHID are rejected by `emit_event()`):

| Event type | Aggregate | Emitted when |
| --- | --- | --- |
| `appointment.booked` | appointment | `POST /api/v1/appointments` |
| `appointment.rescheduled` | appointment | `PATCH /api/v1/appointments/{id}/reschedule` |
| `appointment.cancelled` | appointment | `PATCH /api/v1/appointments/{id}/cancel` |
| `appointment.checked_in` | appointment | `POST /api/v1/appointments/{id}/checkin` |
| `visit.closed` | visit | `VisitWorkflowService.transition(..., CLOSED)` |
| `invoice.paid` | invoice | an invoice becomes fully `paid` by a payment (desk payment, Razorpay webhook or sync, pharmacy cash or Razorpay verify). Not emitted for ₹0 fee-waived invoices created already `paid`. |

The existing WebSocket broadcasts are unchanged; they remain best-effort UI notifications, not the system of record.

---

## Patient notification state (A-05)

`notifications.status` (one row per patient message; `channel` is the channel of the latest send):

```mermaid
stateDiagram-v2
    [*] --> queued: send_notification() + COMMIT
    queued --> sent: worker sends on WhatsApp, or on SMS (WhatsApp failed / not configured)
    queued --> failed: no channel could send (no template, no phone, provider error)
    sent --> delivered: MSG91 delivery report
    delivered --> read: MSG91 read report
    sent --> read: MSG91 read report
    sent --> failed: MSG91 failure report
    sent --> sent: WhatsApp undelivered at fallback_due_at → SMS sent once
    failed --> sent: WhatsApp failure report → SMS sent once
```

Rules: each channel is attempted at most once per notification (`whatsapp_attempted_at` / `sms_attempted_at` are
committed before the provider call); the only retry is an SMS the provider rejected before accepting it (outbox
backoff). A timeout is never retried. Reports never move a status backwards. Outbox events:
`notification.requested`, `notification.sms_fallback`, `notification.reply_received`.


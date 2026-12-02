"""Vendor-neutral patient messaging (A-05b).

Every messaging adapter (MSG91, Twilio, …) exposes:

* ``provider_name`` — the vendor code used in ``notification_templates.provider``;
* ``send_template(channel=, to=, template_ref=, language=, values=, button_payloads=(), document_url=None,
  document_filename=None) -> {"message_id": ...}`` — send an approved template, ``values`` in the template's
  variable order;
* optionally ``send_otp(to=, otp=, expiry_minutes=)`` when the vendor has its own OTP product (MSG91). Vendors
  without it send the tenant's ``otp`` template instead.

Errors never include phone numbers, codes or response bodies.
"""
from __future__ import annotations


class MessagingError(RuntimeError):
    """A vendor could not send the message."""


class MessagingTimeoutError(MessagingError):
    """The vendor did not answer in time: the message may or may not have been sent, so it is not retried."""

"""
Mollie Payments API Client
Client for managing and monitoring payments
"""

from ..core.mollie_base_client import MollieBaseClient


class PaymentsClient(MollieBaseClient):
    """
    Client for Mollie Payments API

    Has no calls of its own: the financial dashboard reads payments with ``get("payments", ...)``.
    """

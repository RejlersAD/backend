"""Stop a decision being recorded on an order that changed after it was opened."""

from rest_framework import serializers
from rest_framework.exceptions import APIException

from .purchase_order_content import approval_rounds
from .requisition_concurrency import RequisitionTimestampField


class StalePurchaseOrder(APIException):
    status_code = 409
    default_code = 'stale_purchase_order'

    def __init__(self):
        super().__init__({
            'code': self.default_code,
            'error': (
                'This purchase order changed since you opened it. '
                'Reload the latest version before continuing.'
            ),
        })


def check_purchase_order_precondition(order, expected_updated_at=serializers.empty):
    """Compare under the caller's row lock, following the recommendation rule.

    Older clients may omit the timestamp only before the first reopened round.
    """
    if expected_updated_at is serializers.empty:
        if approval_rounds(order):
            raise serializers.ValidationError({
                'expected_updated_at': 'Reload this revised purchase order before changing it.',
            })
        return
    try:
        expected_updated_at = RequisitionTimestampField().run_validation(expected_updated_at)
    except serializers.ValidationError as error:
        raise serializers.ValidationError({'expected_updated_at': error.detail}) from error
    if order.updated_at != expected_updated_at:
        raise StalePurchaseOrder()

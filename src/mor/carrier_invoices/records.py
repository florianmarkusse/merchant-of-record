"""The closed sets of a decision on a carrier's difference
(docs/design-carrier-invoices.md §6), apart from the steps that import the
database, so that `mor.db.enums` can load them."""

from enum import StrEnum


class VarianceBearer(StrEnum):
    """Matches `variance_bearer`: who pays a difference."""

    OURS = "ours"
    MERCHANT = "merchant"


class VarianceCause(StrEnum):
    """Matches `variance_cause`: why a bill is not what we held
    (docs/design-architecture.md §9)."""

    MERCHANT_WEIGHT = "merchant_weight"
    MERCHANT_DIMENSIONS = "merchant_dimensions"
    MERCHANT_HS_CODE = "merchant_hs_code"
    MERCHANT_DESCRIPTION = "merchant_description"
    MERCHANT_ADDRESS = "merchant_address"
    RETURN_LABEL = "return_label"  # of a return: we held nothing for it
    OUR_RATE_TABLE = "our_rate_table"
    OUR_DUTY_RATE = "our_duty_rate"
    UNLISTED_SURCHARGE = "unlisted_surcharge"
    CARRIER_ERROR = "carrier_error"  # the bill is wrong: we ask a credit
    OTHER = "other"  # its note says what


def merchant_caused(cause: VarianceCause) -> bool:
    """By the merchant's own data, or the label of a return to it: the only causes it
    can be made to bear."""
    match cause:
        case (
            VarianceCause.MERCHANT_WEIGHT
            | VarianceCause.MERCHANT_DIMENSIONS
            | VarianceCause.MERCHANT_HS_CODE
            | VarianceCause.MERCHANT_DESCRIPTION
            | VarianceCause.MERCHANT_ADDRESS
            | VarianceCause.RETURN_LABEL
        ):
            return True
        case (
            VarianceCause.OUR_RATE_TABLE
            | VarianceCause.OUR_DUTY_RATE
            | VarianceCause.UNLISTED_SURCHARGE
            | VarianceCause.CARRIER_ERROR
            | VarianceCause.OTHER
        ):
            return False


def unexplained(cause: VarianceCause, note: str) -> bool:
    """A cause of none of the kinds, and no note that says what it is."""
    return cause == VarianceCause.OTHER and not note

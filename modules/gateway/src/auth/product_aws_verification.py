"""Behavioural proof that a shared role is product-bound and usable by teammates."""

from src.internal.sts_assume_service import STSAssumeError, assume_role


def verify_product_trust(**kwargs):
    # A second attributed principal must work; an old personal user pin fails.
    assume_role(**{**kwargs, "user_id": "product-team-verification"})
    for replacement in ({"product_id": "wrong-product"}, {"tenant_id": "wrong-tenant"}, {"product_id": None, "tenant_id": None}):
        try:
            assume_role(**{**kwargs, **replacement})
        except STSAssumeError as error:
            if error.code in {"AccessDenied", "AccessDeniedException"}:
                continue
            raise
        raise STSAssumeError("The role must require the product and tenant session tags", code="invalid_product_trust")

from pydantic import BaseModel, Field, PrivateAttr, ValidationError, ValidationInfo, model_validator
from typing import Any, List, Optional
from receipt.models import Category, ReceiptItem

MATH_TOLERANCE = 0.05


class TextExtractionField(BaseModel):
    value: Optional[str] = Field(description="Normalized extracted text value")
    source_text: str = Field(default="", description="Exact source text used as evidence")
    confidence: float = Field(ge=0, le=1, description="Confidence score from 0 to 1")


class AmountExtractionField(BaseModel):
    value: Optional[float] = Field(description="Normalized numeric amount")
    source_text: str = Field(default="", description="Exact source text used as evidence")
    confidence: float = Field(ge=0, le=1, description="Confidence score from 0 to 1")


class CategoryExtractionField(BaseModel):
    value: Category = Field(description="Exact category key from the allowed receipt item categories")
    source_text: str = Field(default="", description="Exact source text used as category evidence")
    confidence: float = Field(ge=0, le=1, description="Confidence score from 0 to 1")


class QuantityExtractionField(BaseModel):
    value: Optional[float] = Field(description="Exact positive quantity from CANT or CANTIDAD, including decimal weights")
    source_text: str = Field(default="", description="Exact source text used as quantity evidence")
    confidence: float = Field(ge=0, le=1, description="Confidence score from 0 to 1")


class Item(BaseModel):
    name: TextExtractionField = Field(
        description="Raw name of the product or inline discount row exactly as printed on the receipt"
    )
    is_discount: bool = Field(
        default=False,
        description="True if this row is a discount/promo deduction printed inside the product table (above Sub-total/totals divider, with a leading or trailing minus sign, e.g. '118.00-' or '-32.00'); False for regular purchased products. Never use for bottom summary discount lines printed below Sub-total.",
    )
    unit_price: Optional[AmountExtractionField] = Field(
        default=None,
        description="Effective price per single unit or per kg paid. If both 'PRECIO REGULAR' and 'PRECIO PROMOCION' (or 'PRECIO OFERTA') are shown, use the promotional price.",
    )
    line_total: AmountExtractionField = Field(
        description="Exact amount printed in TOTAL or IMPORTE for this row. Positive for regular products (do NOT subtract separate discount lines); negative for discount rows (is_discount=True). Do not force 2 decimal places; preserve the exact printed value.",
    )
    quantity: QuantityExtractionField = Field(
        description="Positive quantity from CANT or CANTIDAD. Preserve decimal weights exactly. Use 1 when quantity is not visible or for discount rows."
    )
    category: CategoryExtractionField = Field(
        description="Best category key for the item (use 'other' for discount rows)."
    )


class DiscountLine(BaseModel):
    description: TextExtractionField = Field(
        description="Raw label of the discount or coupon line printed in the bottom totals/summary section"
    )
    amount: AmountExtractionField = Field(
        description="Discount amount as a positive number (e.g., 644.45 for 'DESCUENTO 644.45' or '-644.45', 2.71 for 'Descuento 2.71-')"
    )


class Ticket(BaseModel):
    items: List[Item] = Field(
        description="Sequential top-to-bottom rows from the receipt product table, including regular products (is_discount=False, positive line_total) and in-table discount rows (is_discount=True, negative line_total). Exclude duplicate promo explanation subtitles."
    )
    subtotal: Optional[AmountExtractionField] = Field(
        default=None,
        description="Subtotal amount printed in the bottom summary section, if present.",
    )
    store_name: Optional[TextExtractionField] = Field(
        default=None,
        description="Canonical commercial name of the store where the ticket was issued.",
    )
    tax: Optional[AmountExtractionField] = Field(
        default=None,
        description="Tax line (IVA, IEPS) if printed in the summary section (informational only in Mexico).",
    )
    summary_discounts: List[DiscountLine] = Field(
        default_factory=list,
        description="Discount or coupon lines printed in the BOTTOM totals/payment summary section below Sub-total (e.g., 'DESCUENTO 644.45', 'DESCUENTO $ 179.00', 'Descuento 2.71-'). Never duplicate these as rows in items. Exclude informational 'USTED AHORRO' total-savings messages.",
    )
    total: Optional[AmountExtractionField] = Field(
        default=None,
        description="Final total amount paid (e.g., TOTAL, TOTAL M.N., Total despues de Ahorro). If the TOTAL line is clipped at the margin, verify against the payment line (e.g., CREDITO BANAMEX).",
    )
    _extraction_metadata: dict[str, Any] = PrivateAttr(default_factory=dict)

    @property
    def extraction_metadata(self) -> dict[str, Any]:
        return self._extraction_metadata

    @model_validator(mode="after")
    def validate_math(self, info: ValidationInfo) -> "Ticket":
        if info.context and info.context.get("skip_math_validation"):
            return self
        errors: list[str] = []

        # 1. Row-level check: quantity * unit_price == line_total (for non-discount rows with unit_price)
        for idx, item in enumerate(self.items):
            if item.is_discount:
                continue
            unit_price = item.unit_price.value if item.unit_price is not None else None
            qty = item.quantity.value if item.quantity is not None else None
            line_total = item.line_total.value if item.line_total is not None else None
            if unit_price is None or qty is None or line_total is None or line_total < 0:
                continue

            expected = qty * unit_price
            diff = abs(expected - line_total)
            if diff > MATH_TOLERANCE:
                item_name = (item.name.value or "").strip() or f"item[{idx}]"
                errors.append(
                    f"items[{idx}] ({item_name}): quantity ({qty}) * unit_price ({unit_price:.2f}) = "
                    f"{expected:.2f}, but line_total is {line_total:.2f} "
                    f"(diff={diff:.2f} > {MATH_TOLERANCE:.2f}). "
                    "Re-read quantity, unit_price, and line_total from the receipt image."
                )

        # 2. Receipt-level check: sum(items) - discounts (+ optional tax) == total
        total_val = self.total.value if self.total is not None else None
        if self.items and total_val is not None:
            sum_products = 0.0
            item_discounts_total = 0.0
            for item in self.items:
                lt = item.line_total.value if item.line_total is not None else None
                if lt is None:
                    continue
                if item.is_discount or lt < 0:
                    item_discounts_total += abs(lt)
                else:
                    sum_products += lt

            summary_discounts_total = sum(
                abs(d.amount.value)
                for d in self.summary_discounts
                if d.amount is not None and d.amount.value is not None
            )

            # Deduplicate rollup discounts (e.g., Chedraui prints inline discount rows AND summary DESCUENTO).
            if (
                item_discounts_total > 0
                and summary_discounts_total > 0
                and abs(summary_discounts_total - item_discounts_total) <= MATH_TOLERANCE
            ):
                effective_discounts = item_discounts_total
            else:
                effective_discounts = item_discounts_total + summary_discounts_total

            tax_val = abs(self.tax.value) if (self.tax is not None and self.tax.value is not None) else 0.0

            computed_tax_inclusive = sum_products - effective_discounts
            diff_tax_inclusive = abs(computed_tax_inclusive - total_val)

            computed_tax_exclusive = sum_products - effective_discounts + tax_val
            diff_tax_exclusive = abs(computed_tax_exclusive - total_val)

            matches_inclusive = diff_tax_inclusive <= MATH_TOLERANCE
            matches_exclusive = tax_val > 0 and diff_tax_exclusive <= MATH_TOLERANCE

            if not matches_inclusive and not matches_exclusive:
                if tax_val > 0:
                    computed_desc = (
                        f"{computed_tax_inclusive:.2f} (tax-inclusive) or "
                        f"{computed_tax_exclusive:.2f} (with tax {tax_val:.2f})"
                    )
                    best_diff = min(diff_tax_inclusive, diff_tax_exclusive)
                else:
                    computed_desc = f"{computed_tax_inclusive:.2f}"
                    best_diff = diff_tax_inclusive
                errors.append(
                    f"total: items sum ({sum_products:.2f}) - discounts ({effective_discounts:.2f}) = "
                    f"{computed_desc}, but extracted total is {total_val:.2f} "
                    f"(diff={best_diff:.2f} > {MATH_TOLERANCE:.2f}). "
                    "Re-read item line_totals, discounts, and total from the receipt image."
                )

        if errors:
            raise ValueError("; ".join(errors))

        return self
    
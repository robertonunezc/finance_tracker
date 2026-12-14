from decimal import Decimal, InvalidOperation
from receipt.models import Category

EXTRACTION_VALIDATION_MAX_ATTEMPTS = 3
REPAIR_ERROR_LIMIT = 8
CATEGORY_OPTIONS_PROMPT = "\n".join(
    f"- {value}: {label}" for value, label in Category.choices
)
EXTRACTION_PROMPT=f"""
Extract all readable text from this grocery receipt and structure it as Ticket object.
The tickets are from Mexico so are in Spanish.
First identify the product table header and its columns before extracting rows.
Common item columns:
- CANT, CANTIDAD, CANT. -> quantity. This may be a decimal weight such as 0.545, 2.065, or 3.865.
- DESCRIPCION, ARTICULO, PRODUCTO -> raw item name
- PRECIO, PRICE, P.U., UNIT PRICE -> unit_price
- TOTAL, IMPORTE -> line_total
- The item name and receipt context -> category
For each row in the product table, extract values top-to-bottom in the order they appear by matching the row values to the detected column positions.
The quantity data can be in a column with names like: CANT, CANTIDAD. If a quantity value is visible in the row, use the exact numeric value, including decimals below 1. Never round, truncate, or coerce quantity to an integer. Only return 1 when no quantity is readable for that specific row.
Always extract the raw item name, do not hallucinate or correct it; use exactly what appears on the receipt.
For the store name, prefer the canonical commercial name that appears on the receipt. If the receipt includes legal suffixes such as SA DE CV, S.A. DE C.V., S.A. DE C.V, SOCIEDAD ANONIMA, or similar, normalize them away in the final store_name value.
For regular product rows, line_total is always the exact positive amount printed in the TOTAL or IMPORTE column for that row. Never subtract a separate discount line from a product's line_total.
If TOTAL/IMPORTE is not present but unit price and quantity are visible, calculate line_total as quantity multiplied by unit_price and use the full row as source_text with lower confidence.
unit_price means the single-item price from PRECIO, PRICE, P.U., or UNIT PRICE. If both 'PRECIO REGULAR' and 'PRECIO PROMOCION' (or 'PRECIO OFERTA') are shown, use the promotional price. If no unit price column is present, return null for unit_price.
Examples of regular product rows:
- "0.545 AGUACATE KG ... PRECIO 39.80 TOTAL 21.69" -> is_discount false, quantity 0.545, unit_price 39.80, line_total 21.69.
- "2 CORAZON LECHUGA ... PRECIO 15.80 TOTAL 31.60" -> is_discount false, quantity 2, unit_price 15.80, line_total 31.60.

How to handle discounts (classify by WHERE the discount appears on the receipt, NOT by whether it has a minus sign):
1. Inline discount directly underneath a product row inside the product table (above the Sub-total / dashed divider, often with a trailing or leading minus sign):
   Extract it as a row in items right where it appears, with is_discount=true and a NEGATIVE line_total.
   Example: "4x2 - En Cereales  118.00-" -> name "4x2 - En Cereales", is_discount true, quantity 1, line_total -118.00.
2. Negative discount rows grouped at the end of the product list (still inside the product table, above the Sub-total / dashed divider):
   Extract each negative product/discount row in items with is_discount=true and a NEGATIVE line_total.
   Example: "-1 597 MASON GLASSIA 1 PZA  -32.00" -> name "MASON GLASSIA 1 PZA", is_discount true, quantity 1, line_total -32.00.
   IMPORTANT: Do NOT also extract explanatory promo subtitles that only repeat or sum the negative rows immediately above them (e.g., "Compra 2/Gratis 1 @ -32.00" or "Compra 3/Gratis 1 @ -34.87").
3. Bottom summary/payment-breakdown discount lines printed BELOW Sub-total or the product-table divider (e.g., "DESCUENTO  644.45", "DESCUENTO $ 179.00", or Costco's "Descuento  2.71-"):
   Extract these ONLY in summary_discounts (NEVER as a row in items) with amount as a POSITIVE number (e.g., 644.45 or 2.71).
   Do NOT put informational total-savings messages like "USTED AHORRO" (that are not subtracted from the subtotal/items to reach total) into summary_discounts.

For item category, choose exactly one category key from this list. Return the key, not the Spanish label and not a translated word:
{CATEGORY_OPTIONS_PROMPT}
Use "other" for discount rows or when no specific category fits. For category source_text, use the raw item name or visible row text that supports the category decision.
Examples:
- "TIENDAS CHEDRAUI SA DE CV" -> "chedraui"
- "Soriana S.A. de C.V." -> "soriana"
- "Walmart de México S.A. de C.V." -> "walmart"
If the store name is unclear, return null.
Extract subtotal, summary_discounts, tax, store_name, and total from the bottom summary section when present. If a field is not visible on the receipt, return null (or an empty list for summary_discounts).
If the printed TOTAL line is clipped or cut off at the margin, verify it against the payment line right below it (e.g., CREDITO BANAMEX, TARJETA, EFECTIVO).
For every receipt-level field and every item field, return an object with:
- value: the normalized extracted value
- source_text: the exact visible text snippet used as evidence
- confidence: a number from 0 to 1 indicating how confident you are
Use lower confidence when the receipt image is blurry, the amount is ambiguous, the source text does not clearly support the value, or you are guessing.
Return ONLY valid JSON, no markdown formatting.
"""
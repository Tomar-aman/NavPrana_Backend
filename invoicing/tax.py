"""
The GST arithmetic, kept free of Django so it can be tested on its own.

Every figure on an invoice or credit note comes out of :func:`compute`.

Rules it applies:

* Prices on the storefront include GST, so tax is taken *out* of the amount
  (``amount / (1 + rate)``), never added on top of it.
* Order-level discounts (coupon, prepaid discount, extra discount on an
  offline sale) are shared across the goods lines in proportion to their
  value and reduce each line's taxable value. Charges (delivery, COD handling)
  are never discounted.
* Charges are part of one composite supply with the goods, so they are taxed
  at the highest goods rate on the document.
* Intra-state sales split the tax into equal CGST and SGST; inter-state sales
  put all of it in IGST.
* Each line is rounded to paise. The grand total is rounded to the rupee, or
  pinned to ``target_total`` when the caller knows exactly what was charged,
  and the difference is shown as round-off.
"""

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from typing import List, Optional

PAISE = Decimal('0.01')
RUPEE = Decimal('1')
ZERO = Decimal('0.00')
HUNDRED = Decimal('100')

#: A rounding gap bigger than this means the caller's target total does not
#: describe the same sale, and the document must not be issued.
MAX_ROUND_OFF = Decimal('1.00')


class TaxError(ValueError):
    """The inputs cannot produce a valid tax document."""


def q2(value):
    return Decimal(value).quantize(PAISE, rounding=ROUND_HALF_UP)


@dataclass
class LineInput:
    description: str
    quantity: Decimal
    unit_price: Decimal
    gst_rate: Decimal
    hsn_code: str = ''
    uqc: str = 'NOS'
    kind: str = 'goods'  # 'goods' or 'charge'
    prices_include_gst: bool = True
    product_id: Optional[int] = None


@dataclass
class LineResult:
    description: str
    kind: str
    hsn_code: str
    uqc: str
    quantity: Decimal
    unit_price: Decimal
    gross: Decimal
    discount: Decimal
    taxable_value: Decimal
    gst_rate: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    total: Decimal
    product_id: Optional[int] = None

    @property
    def tax(self):
        return self.cgst + self.sgst + self.igst


@dataclass
class TaxResult:
    lines: List[LineResult] = field(default_factory=list)
    taxable_value: Decimal = ZERO
    cgst: Decimal = ZERO
    sgst: Decimal = ZERO
    igst: Decimal = ZERO
    round_off: Decimal = ZERO
    grand_total: Decimal = ZERO
    intra_state: bool = True

    @property
    def total_tax(self):
        return self.cgst + self.sgst + self.igst

    @property
    def discount(self):
        return sum((line.discount for line in self.lines), ZERO)


def _split(tax, intra_state):
    """CGST and SGST are always equal halves; IGST takes the whole."""
    if intra_state:
        half = q2(tax / 2)
        return half, half, ZERO
    return ZERO, ZERO, tax


def compute(lines, discount=ZERO, intra_state=True, target_total=None):
    """
    Work out every line and total for a document.

    ``lines`` is a list of :class:`LineInput`; ``discount`` an order-level
    amount (rupees, including GST) to share over the goods lines.
    """
    lines = list(lines)
    if not lines:
        raise TaxError('A tax document needs at least one line.')

    discount = q2(discount or ZERO)
    if discount < 0:
        raise TaxError('Discount cannot be negative.')

    goods = [line for line in lines if line.kind == 'goods']
    gross = {id(line): q2(Decimal(line.unit_price) * Decimal(line.quantity)) for line in lines}
    for line in lines:
        if Decimal(line.quantity) <= 0:
            raise TaxError(f'Quantity must be positive: {line.description}')
        if gross[id(line)] < 0:
            raise TaxError(f'Amount cannot be negative: {line.description}')

    goods_gross = sum((gross[id(line)] for line in goods), ZERO)
    # A discount can never take the goods below zero.
    discount = min(discount, goods_gross)

    shares = {}
    remaining = discount
    for index, line in enumerate(goods):
        if index == len(goods) - 1:
            share = remaining
        elif goods_gross:
            share = q2(discount * gross[id(line)] / goods_gross)
        else:
            share = ZERO
        share = min(share, gross[id(line)], remaining)
        shares[id(line)] = share
        remaining -= share

    charge_rate = max((Decimal(line.gst_rate) for line in goods), default=None)

    result = TaxResult(intra_state=intra_state)
    net_total = ZERO
    for line in lines:
        rate = Decimal(line.gst_rate) if line.kind == 'goods' or charge_rate is None else charge_rate
        if rate < 0:
            raise TaxError(f'GST rate cannot be negative: {line.description}')
        line_gross = gross[id(line)]
        share = shares.get(id(line), ZERO)
        net = line_gross - share
        if line.prices_include_gst:
            taxable = q2(net * HUNDRED / (HUNDRED + rate))
            cgst, sgst, igst = _split(net - taxable, intra_state)
            # Equal halves can leave a paisa over; it stays in the taxable
            # value so taxable + tax is still exactly the price paid.
            taxable = net - cgst - sgst - igst
            total = net
        else:
            taxable = net
            cgst, sgst, igst = _split(q2(net * rate / HUNDRED), intra_state)
            total = net + cgst + sgst + igst
        result.lines.append(LineResult(
            description=line.description,
            kind=line.kind,
            hsn_code=line.hsn_code,
            uqc=line.uqc,
            quantity=Decimal(line.quantity),
            unit_price=q2(line.unit_price),
            gross=line_gross,
            discount=share,
            taxable_value=taxable,
            gst_rate=rate,
            cgst=cgst,
            sgst=sgst,
            igst=igst,
            total=total,
            product_id=line.product_id,
        ))
        result.taxable_value += taxable
        result.cgst += cgst
        result.sgst += sgst
        result.igst += igst
        net_total += total

    if target_total is None:
        grand = net_total.quantize(RUPEE, rounding=ROUND_HALF_UP)
    else:
        grand = q2(target_total)
        if abs(grand - net_total) > MAX_ROUND_OFF:
            raise TaxError(
                f'Lines add up to ₹{net_total} but the amount charged was ₹{grand}.'
            )
    result.grand_total = q2(grand)
    result.round_off = q2(grand - net_total)
    return result


def scale(result_lines, fraction):
    """
    Lines for a partial credit note: each original line scaled by ``fraction``.

    Returned as :class:`LineInput` so they go through :func:`compute` again
    and the tax is re-derived rather than scaled (which would drift in paise).
    """
    fraction = Decimal(fraction)
    out = []
    for line in result_lines:
        amount = q2(Decimal(line.total) * fraction)
        if amount <= 0:
            continue
        out.append(LineInput(
            description=line.description,
            quantity=Decimal('1'),
            unit_price=amount,
            gst_rate=Decimal(line.gst_rate),
            hsn_code=line.hsn_code,
            uqc=line.uqc,
            # Already the post-discount value, and already a goods/charge mix
            # at the right rates, so every line is treated as goods here.
            kind='goods',
            product_id=getattr(line, 'product_id', None),
        ))
    return out

from decimal import Decimal, ROUND_HALF_EVEN

from fastapi.templating import Jinja2Templates
from integrations.anki import Postprocessor


def format_coverage(value: float) -> str:
    return str(Decimal(str(value)).quantize(Decimal("0.1"), rounding=ROUND_HALF_EVEN))


templates = Jinja2Templates(directory="templates")
templates.env.filters["format_coverage"] = format_coverage
postprocessor = Postprocessor()

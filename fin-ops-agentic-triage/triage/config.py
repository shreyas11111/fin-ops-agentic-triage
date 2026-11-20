"""Policy limits in one place, so they're reviewed like code, not buried in prompts."""
import os

AUTO_LIMIT_USD = float(os.getenv("AUTO_LIMIT_USD", "10000"))
LARGE_WITHDRAWAL_THRESHOLD_USD = float(os.getenv("LARGE_WITHDRAWAL_THRESHOLD_USD", "50000"))
AMOUNT_TOLERANCE_USD = float(os.getenv("AMOUNT_TOLERANCE_USD", "1.00"))
MIN_CONFIDENCE = float(os.getenv("MIN_CONFIDENCE", "0.80"))
DUPLICATE_WINDOW_HOURS = float(os.getenv("DUPLICATE_WINDOW_HOURS", "24"))

# NACHA return codes where one automatic retry is reasonable (funds-related).
RETRYABLE_ACH_CODES = frozenset({"R01", "R09"})

# Token prices are deliberately not hard-coded: set them for your model and region.
PRICE_INPUT_PER_1K = float(os.getenv("PRICE_INPUT_PER_1K", "0"))
PRICE_OUTPUT_PER_1K = float(os.getenv("PRICE_OUTPUT_PER_1K", "0"))

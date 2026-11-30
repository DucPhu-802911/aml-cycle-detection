"""Pipeline parameters. Defaults reproduce the original course project (RT04)."""
from dataclasses import dataclass, field

RAW_COLUMNS = [
    "Timestamp", "From Bank", "From Account", "To Bank", "To Account",
    "Amount Received", "Receiving Currency", "Amount Paid",
    "Payment Currency", "Payment Format", "Is Laundering",
]

# Empirically derived from cross-currency transactions in the IBM AMLworld HI-Small simulator
# (median Amount Received / Amount Paid where Receiving Currency == 'US Dollar').
FX_TO_USD: dict[str, float] = {
    "US Dollar": 1.0,
    "Euro": 1.1718,
    "UK Pound": 1.2917,
    "Swiss Franc": 1.0929,
    "Canadian Dollar": 0.7580,
    "Australian Dollar": 0.7078,
    "Shekel": 0.2961,
    "Saudi Riyal": 0.2666,
    "Brazil Real": 0.1771,
    "Yuan": 0.1493,
    "Mexican Peso": 0.0473,
    "Rupee": 0.0136,
    "Ruble": 0.0129,
    "Yen": 0.0095,
    "Bitcoin": 11881.62,
}


@dataclass
class Config:
    transactions: str
    accounts: str
    patterns: str | None
    out_dir: str = "data/processed"
    # Detection rule (fixed on the 2022-09-05 development day, never tuned on the rest)
    window_hours: int = 24            # max gap between two consecutive steps
    max_window_hours: int = 72        # cycles are searched once at this window, smaller windows are filters
    hub_threshold: int = 1000         # drop accounts with more than this many transactions (in + out)
    # Multi-typology rules (calibrated strictly on dev_day = 2022-09-05)
    fan_out_min_peers: int = 5        # ACH outgoing to >= 5 distinct recipients in a calendar day
    pass_through_min_in: int = 3      # ACH incoming from >= 3 distinct senders AND
    pass_through_min_out: int = 2     # ACH outgoing to >= 2 distinct recipients in a calendar day
    sensitivity_windows: list[int] = field(default_factory=lambda: [6, 12, 24, 48, 72])
    dev_day: str = "2022-09-05"
    # Spark
    shuffle_partitions: int = 16
    driver_memory: str = "8g"

"""Pipeline parameters. Defaults reproduce the original course project (RT04)."""
from dataclasses import dataclass, field

RAW_COLUMNS = [
    "Timestamp", "From Bank", "From Account", "To Bank", "To Account",
    "Amount Received", "Receiving Currency", "Amount Paid",
    "Payment Currency", "Payment Format", "Is Laundering",
]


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
    sensitivity_windows: list[int] = field(default_factory=lambda: [6, 12, 24, 48, 72])
    dev_day: str = "2022-09-05"
    # Spark
    shuffle_partitions: int = 16
    driver_memory: str = "8g"

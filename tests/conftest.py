

def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "snapshot_ids: asserts specific entries of the committed sanctions snapshot; the daily refresh "
        "deselects these, since OFAC/UN may legitimately delist an entry",
    )

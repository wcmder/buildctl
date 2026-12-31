# Expected permissions are independent of the runner's command construction.
PROFILES = (
    ("research", False, False), ("plan", False, False), ("build", True, False),
    ("validate", True, False), ("review", False, False), ("followup", False, False),
    ("summary", False, False), ("research", True, True), ("execute", True, True),
    ("validate", True, True), ("research", False, False, "standalone"),
    ("validate", True, False, "standalone"), ("build", True, False, "artifact"),
)

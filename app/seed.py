from . import db

db.init()
for firm, role, label in [("Northbridge", "write", "northbridge-writer"),
                          ("Northbridge", "read", "northbridge-reader"),
                          ("Northbridge", "support", "northbridge-support"),
                          ("Other Firm", "write", "other-writer")]:
    print(f"{label:22} {db.create_key(firm, role, label)}")
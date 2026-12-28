"""Every test runs against a made-up portal address, whatever is set on this computer."""

import os

os.environ["TAXDOME_BASE"] = "https://portal.example.com"

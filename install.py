#!/usr/bin/env python3
"""Install the verified dependencies. Run inside a virtual environment."""
import subprocess
import sys

if sys.version_info < (3, 12):
    raise SystemExit("Use Python 3.12 or newer.")
if sys.prefix == sys.base_prefix:
    raise SystemExit("Create a virtual environment first: python3 -m venv .venv")

# The PyPI release of discord.py-self predates the required streams API.
# The extension declares >=2.2.0, but compatible SDK code is still alpha.
# Install separately to avoid rejection due to conflicting version metadata.
subprocess.check_call([
    sys.executable, "-m", "pip", "install",
    "discord.py-self @ git+https://github.com/dolfies/discord.py-self.git@f3301d9a0a8561885c926a98524db37734b4cf67",
    "av==19.0.2", "davey==0.2.0", "tzdata==2026.6",
])
subprocess.check_call([
    sys.executable, "-m", "pip", "install", "--no-deps", "discord-native-voice==0.1.1",
])
print("Installed. Configure TOKEN in discord_dm_clipper.py, then run: python discord_dm_clipper.py --check")

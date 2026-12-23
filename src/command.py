#!/usr/local/bin/python3 -I
"""exec's command, installed as `/usr/local/bin/exec`. exec's package is
kept outside `site-packages` so nothing else imports it, and `-I` leaves
the path without this script's own folder."""

import sys

sys.path.insert(0, "/usr/local/lib/unicon-exec")

from exec.main import main

sys.exit(main(sys.argv))

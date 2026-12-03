#!/usr/bin/env python3
"""Print a fresh master key pair for the admin credential vault.

Usage::

    api/.venv/bin/python scripts/generate_credentials_key.py

Exactly two lines reach stdout -- ``CREDENTIALS_MASTER_KEY`` (base64 of 32
random bytes) and ``CREDENTIALS_MASTER_KEY_ID=v1`` -- and nothing else.  The
script writes no file, needs no argument and logs nothing: the value is meant
to be pasted into the deployment's secret store, never into a ticket, a shell
history shared with others, or this repository.
"""

import base64
import secrets


def main() -> None:
    key = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    print(f"CREDENTIALS_MASTER_KEY={key}")
    print("CREDENTIALS_MASTER_KEY_ID=v1")


if __name__ == "__main__":
    main()

#!/usr/bin/env bash
# Generate the RS256 key pair the API uses to sign access tokens.
# Prints two .env lines; paste them into .env (newlines escaped as \n).
set -euo pipefail
dir="${1:-.}"
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out "$dir/jwt_private.pem"
openssl rsa -in "$dir/jwt_private.pem" -pubout -out "$dir/jwt_public.pem" 2>/dev/null
python3 - "$dir" <<'PY'
import pathlib, sys
d = pathlib.Path(sys.argv[1])
priv = (d / "jwt_private.pem").read_text().strip().replace("\n", "\\n")
pub = (d / "jwt_public.pem").read_text().strip().replace("\n", "\\n")
print(f"JWT_PRIVATE_KEY={priv}")
print(f"JWT_PUBLIC_KEY={pub}")
PY

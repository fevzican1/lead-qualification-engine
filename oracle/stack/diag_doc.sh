#!/usr/bin/env bash
echo "=== USERS (hash prefix) ==="
sudo docker exec nv-documenso-db psql -U documenso -d documenso -c 'SELECT "id","email","name", left("password",4) AS hash4, "emailVerified" IS NOT NULL AS verified FROM "User" ORDER BY "id";' 2>&1 | head -30

echo ""
echo "=== HASH LIB IN CONTAINER ==="
sudo docker exec nv-documenso sh -c 'find /app -maxdepth 6 \( -name "argon2*" -o -name "bcrypt*" \) 2>/dev/null | head -20' 2>&1 | head -25
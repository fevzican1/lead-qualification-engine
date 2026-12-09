#!/usr/bin/env bash
echo "=== GENERATE HASHES ==="
sudo docker exec -i nv-documenso node < /tmp/gen_hash.js 2>&1 | head

echo ""
echo "=== WHICH HASHER (source grep) ==="
sudo docker exec nv-documenso sh -c 'grep -roE "Bcrypt|Argon2id|argon2id|bcrypt" /app/apps/remix/build/server 2>/dev/null | head -25' 2>&1 | head -30
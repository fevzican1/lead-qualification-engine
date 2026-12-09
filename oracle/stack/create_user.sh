#!/usr/bin/env bash
HASH=$(sudo docker exec -i nv-documenso node < /tmp/gen_hash.js 2>/dev/null | sed -n 's/^OSLO_BCRYPT|\(.*\)|verify=.*/\1/p')
echo "HASH=$HASH"
sudo docker exec nv-documenso-db psql -U documenso -d documenso -c "INSERT INTO \"User\" (\"email\",\"name\",\"password\",\"emailVerified\") VALUES ('admin@devsolvev2.com','DevSolve Admin','$HASH', now()) ON CONFLICT (\"email\") DO UPDATE SET \"password\"=EXCLUDED.\"password\", \"emailVerified\"=now(), \"name\"='DevSolve Admin';" 2>&1
sudo docker exec nv-documenso-db psql -U documenso -d documenso -c "SELECT \"id\",\"email\",\"name\",(left(\"password\",4)) AS h4,\"emailVerified\" FROM \"User\" WHERE \"email\"='admin@devsolvev2.com';" 2>&1
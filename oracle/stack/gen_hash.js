async function main() {
  const pw = "DvsAdmin2026x";
  const { Bcrypt } = await import("oslo/password");
  const bc = new Bcrypt();
  const hash = await bc.hash(pw);
  const ok = await bc.verify(hash, pw);
  console.log("OSLO_BCRYPT|" + hash + "|verify=" + ok);
}
main();
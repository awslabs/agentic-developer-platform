// Runs before the selected original tests in both the parent and test process.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

const contract = JSON.parse(readFileSync(new URL("./source-contract.json", import.meta.url)));
const digest = (content) => createHash("sha256").update(content).digest("hex");
assert.equal(process.versions.node, contract.runtime.version, "Selected Node check version changed");
assert.equal(digest(readFileSync(process.execPath)), contract.runtime.binary_sha256,
  "Selected Node check binary changed");
for (const [name, expected] of Object.entries(contract.readonly_files)) {
  assert.equal(digest(readFileSync(resolve(name))), expected, `Read-only Product source changed: ${name}`);
}
const manifest = JSON.parse(readFileSync("package.json"));
assert.ok([">=22", ">=24"].includes(manifest.engines?.node), "Unexpected Product Node engine selection");
// Stage-specific >=22 -> >=24 enforcement belongs to the runtime upgrade oracle.
manifest.engines.node = ">=22";
assert.deepEqual(manifest, contract.baseline_package, "Unrelated Product package fields changed");

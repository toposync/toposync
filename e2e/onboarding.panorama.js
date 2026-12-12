const assert = require("node:assert/strict");
const { createHash } = require("node:crypto");
const fs = require("node:fs/promises");
const path = require("node:path");

const read = async filename => JSON.parse(await fs.readFile(filename, "utf8"));

// Check the isolated run on disk. This must remain usable after the server has
// shut down, including when a scan stopped with an unverified movement.
async function verifyPanorama(directory, job) {
  const root = path.join(directory, "data/runtime/cameras/source-panorama");
  assert.match(job.id, /^[a-f0-9]{32}$/);
  assert.match(job.artifact_id, /^[a-f0-9]{32}$/);
  const source = path.join(root, "jobs", job.id);
  const artifact = path.join(root, "artifacts", job.artifact_id);
  const scan = await read(path.join(source, "scan-manifest.json"));
  const report = await read(path.join(artifact, "report.json"));
  const model = await read(path.join(artifact, "model.json"));
  assert.equal((await read(path.join(artifact, "artifact.json")))._job_id, job.id);
  assert.equal(scan.acquisition_policy.version, 4);
  assert.equal(job.capture_goal, "initial_region");
  assert.equal(job.recognize_presets, false);
  assert.ok((await fs.stat(path.join(source, "initial-reference.png"))).size > 0);

  const commands = scan.region_commands;
  const closing = commands.filter(command => command.returning).length;
  const opening = commands.length - closing;
  assert.ok(opening <= 30 && closing <= 5, "Excesso de comandos de aquisição ou de retorno");
  assert.ok(Number.isFinite(scan.active_seconds) && scan.active_seconds <= 420);
  const uncertain = commands.findIndex(command => command.state === "uncertain");
  if (uncertain !== -1) assert.equal(uncertain, commands.length - 1, "Novo comando após perda de confirmação");

  const ids = scan.captures.map(frame => frame.id).sort();
  assert.ok(ids.length > 0 && ids.length <= 32);
  assert.equal(new Set(ids).size, ids.length);
  assert.equal(ids.length, job.captures_accepted);
  let bytes = 0;
  for (const frame of scan.captures) {
    const image = await fs.readFile(path.join(source, path.basename(frame.path)));
    bytes += image.length;
    assert.equal(createHash("sha256").update(image).digest("hex"), frame.sha256, frame.id);
    if (frame.region_command_id) assert.ok(commands.some(command => command.id === frame.region_command_id));
  }
  assert.ok(bytes <= 288 * 1024 * 1024);
  assert.deepEqual([...report.source_ids].sort(), ids);
  assert.deepEqual(report.omitted_source_ids, []);
  assert.deepEqual(model.captures.map(frame => frame.id).sort(), ids);
  const decision = job.coverage_progress.decision;
  assert.deepEqual([...decision.observed.connected_captures].sort(), ids);
  assert.ok(decision.criteria.reference_preserved && decision.criteria.connected);

  const returned = job.outcomes.return === "verified";
  assert.equal(returned, job.physical_state === "restored");
  const fit = await read(path.join(source, "return-validation.json")).catch(error => {
    if (error.code !== "ENOENT") throw error;
    return null;
  });
  if (returned) {
    assert.ok(fit?.verified && fit.overlap >= 0.85);
    assert.ok(Number.isFinite(fit.displacement) && fit.displacement >= 0 && fit.displacement <= 3);
  }
  return {
    originals: ids.length, acquisitionCommands: opening, returnCommands: closing,
    uncertainMovement: uncertain !== -1, activeSeconds: scan.active_seconds,
    returnPixels: fit?.displacement ?? null, geometryApproved: report.quality.status === "ready",
  };
}

module.exports = { verifyPanorama };

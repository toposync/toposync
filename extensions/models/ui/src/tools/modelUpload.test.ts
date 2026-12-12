import { strict as assert } from "node:assert";
import { test } from "node:test";
import { modelImportErrorKey, selectModelFiles } from "./modelResources";
import { uploadModel } from "./modelUpload";

const signal = new AbortController().signal;

function model(document: object, binary?: Uint8Array) {
  const json = JSON.stringify({ asset: { version: "2.0" }, ...document });
  if (!binary) return new File([json], "scene.gltf");
  const chunk = new TextEncoder().encode(json.padEnd(Math.ceil(json.length / 4) * 4));
  const header = new Uint32Array([0x46546c67, 2, 28 + chunk.length + binary.length, chunk.length, 0x4e4f534a]);
  return new File([header, chunk, new Uint32Array([binary.length, 0x004e4942]), new Uint8Array(binary)], "scene.glb");
}

function texture(uri: string) {
  return model({ images: [{ uri }] });
}

test("collects distinct buffer and image names in document order and ignores unrelated files", async () => {
  const entry = model({
    images: [{ uri: "./tinta%20azul.png" }, { uri: "tinta azul.png" }, { uri: "preview.png" }, { uri: "data:image/png;base64,AA==" }],
    buffers: [{ uri: "p%2Bq.bin", byteLength: 2 }, { uri: "data:application/octet-stream,%FF", byteLength: 1 }],
  });
  const files = ["unrelated.png", "preview.png", "tinta azul.png", "p+q.bin"].map(name => new File(["ab"], name));
  const selection = await selectModelFiles([entry, ...files], signal);
  assert.deepEqual(selection.resources.map(item => item.filename), ["p+q.bin", "tinta azul.png", "preview.png"]);
  assert.deepEqual(selection.resources.map(item => item.file), [files[3], files[2], files[1]]);
});

test("checks nested keys without interpreting punctuation or escapes inside strings", async () => {
  const extras = { label: 'a:b,"c":\\', object: [{ label: '":\\":' }] };
  await selectModelFiles([model({ extras })], signal);
  const duplicate = String.raw`{"asset":{"version":"2.0"},"images":[{"uri":"x.png","\u0075ri":"y.png"}]}`;
  await assert.rejects(selectModelFiles([new File([duplicate], "scene.gltf"), new File(["y"], "y.png")], signal), /invalid_model/);
});

test("reads a GLB with both embedded and external resources", async () => {
  const entry = model({
    buffers: [{ byteLength: 3 }], bufferViews: [{ buffer: 0, byteLength: 3 }],
    images: [{ bufferView: 0, mimeType: "image/png" }, { uri: "%C3%A1gua.png" }],
  }, new Uint8Array([1, 2, 3, 0]));
  const selection = await selectModelFiles([entry, new File(["x"], "água.png")], signal);
  assert.deepEqual(selection.resources.map(item => item.filename), ["água.png"]);
});

test("rejects malformed documents, chunks, missing resources and conflicting names before any upload", async () => {
  const files = [
    [new File(["invalid"], "scene.gltf")], [new File(["invalid"], "scene.glb")],
    [model({ asset: { version: "1.0" } })], [model({ buffers: [{ byteLength: 1 }] })],
    [model({ buffers: [{ byteLength: 3 }] }, new Uint8Array([1, 2, 3, 1]))],
    [model({ images: [{ bufferView: 2, mimeType: "image/png" }] })],
    [model({ buffers: [{ uri: "a.bin", byteLength: 4 }] }), new File(["x"], "a.bin")],
    [model({ buffers: [{ uri: "data:application/octet-stream;base64,AA==", byteLength: 2 }] })],
    [texture("data:image/png;base64,AB==")], [texture("data:image/png,%FE%")],
    [texture("missing.png")], [texture("empty.png"), new File([], "empty.png")],
    [texture("image.png"), new File(["1"], "image.png"), new File(["2"], "Image.png")],
    [texture("scene.gltf")], [model({}), model({})],
    [model({ images: [{ uri: "água.png" }, { uri: "a\u0301gua.png" }] }), new File(["x"], "água.png")],
  ];
  for (const uri of ["https://outside.invalid/a", "//host/a", "blob:abc", "../a", ".%2Fa", "%252fa", "a\\b",
    "a/b", "a%00b", "a?b", "a#b", "a%", "CON .png", "generation.JSON", "%20a", "a."]) {
    files.push([texture(uri)]);
  }
  const original = globalThis.fetch;
  let requests = 0;
  globalThis.fetch = async () => { requests++; throw new Error("Unexpected upload"); };
  try {
    for (const selection of files) {
      await assert.rejects(uploadModel(selection, signal, () => assert.fail()), error =>
        /^ext\.models\.error\.(invalid_model|ambiguous_name|pick_entry|unsafe_resource|missing_resource)$/.test(modelImportErrorKey(error)));
    }
    assert.equal(requests, 0);
  } finally {
    globalThis.fetch = original;
  }
});

test("renamed, misplaced and truncated uploads never reach preview or trigger an automatic retry", async () => {
  const original = globalThis.fetch;
  try {
    for (const change of [{ filename: "other.png" }, { dir: "other" }, { size_bytes: 0 }]) {
      const sent: string[] = [];
      globalThis.fetch = async (_url, options) => {
        const form = options!.body as FormData;
        const file = form.get("file") as File;
        sent.push(file.name);
        return Response.json({ dir: "test", filename: file.name, size_bytes: file.size, ...(sent.length === 2 ? change : {}) });
      };
      await assert.rejects(uploadModel([texture("preview.png"), new File(["x"], "preview.png")], signal, () => assert.fail()), /upload_failed/);
      assert.deepEqual(sent, ["scene.gltf", "preview.png"]);
    }
  } finally {
    globalThis.fetch = original;
  }
});

test("late success after cancellation cannot start a second upload or preview", async () => {
  const controller = new AbortController();
  const original = globalThis.fetch;
  let requests = 0;
  globalThis.fetch = async (_url, options) => {
    requests++;
    const file = (options!.body as FormData).get("file") as File;
    controller.abort();
    return Response.json({ dir: "test", filename: file.name, size_bytes: file.size });
  };
  try {
    await assert.rejects(uploadModel([texture("image.png"), new File(["x"], "image.png")], controller.signal, () => assert.fail()), { name: "AbortError" });
    assert.equal(requests, 1);
  } finally {
    globalThis.fetch = original;
  }
});

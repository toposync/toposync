"""Synthetic model packages, with no file access or renderer required."""

import json
import struct

import pytest

from toposync_ext_models.package_resources import model_resource_sizes


def gltf(**fields):
    return json.dumps({"asset": {"version": "2.0"}, **fields}).encode()


def chunk(kind, content):
    return struct.pack("<I4s", len(content), kind) + content


def glb(document, *chunks):
    padded = document + b" " * (-len(document) % 4)
    body = chunk(b"JSON", padded) + b"".join(chunks)
    return struct.pack("<4sII", b"glTF", 2, len(body) + 12) + body


def rejected(name, data):
    with pytest.raises(ValueError, match="^invalid_model_resources$"):
        model_resource_sizes(name, data)


def test_only_declared_buffers_and_images_are_returned_once_in_original_spelling():
    data = gltf(
        buffers=[
            {"byteLength": 60, "uri": "geometria.bin"},
            {"byteLength": 1, "uri": "./dados.mesh"},
        ],
        images=[
            {"uri": "tinta%20azul.png"},
            {"uri": "tinta azul.png"},
            {"uri": "./%C3%A1rvore%2Bfolhas.jpg"},
            {"uri": "preview.png"},
        ],
        extras={"uri": "unrelated.png", "file": "ignored.json"},
    )
    assert list(model_resource_sizes("cena 1.GLTF", data).items()) == [
        ("geometria.bin", 60),
        ("dados.mesh", 1),
        ("tinta azul.png", 1),
        ("árvore+folhas.jpg", 1),
        ("preview.png", 1),
    ]


def test_each_filename_uses_the_greatest_declared_minimum():
    data = gltf(
        buffers=[
            {"uri": "tinta%20azul.png", "byteLength": 15},
            {"uri": "./tinta azul.png", "byteLength": 32.0},
            {"uri": "tinta azul.png", "byteLength": 8},
        ],
        images=[{"uri": "tinta azul.png"}, {"uri": "fundo.webp"}],
    )
    assert model_resource_sizes("cena.gltf", data) == {"tinta azul.png": 32, "fundo.webp": 1}


def test_embedded_images_and_buffers_are_not_external_files():
    data = gltf(
        buffers=[
            {"byteLength": 2, "uri": "data:application/gltf-buffer;base64,AAE="},
            {"byteLength": 2, "uri": "data:application/octet-stream,%00%ff"},
        ],
        bufferViews=[{"buffer": 1, "byteOffset": 1, "byteLength": 1}],
        images=[
            {"mimeType": "image/png", "bufferView": 0},
            {"uri": "data:image/jpeg;base64,/9g="},
            {"uri": "data:image/webp,ABC%20"},
        ],
    )
    assert model_resource_sizes("arquivo.gltf", data) == {}


def test_glb_reads_only_json_and_accepts_binary_padding_and_external_files():
    document = gltf(
        buffers=[{"byteLength": 5}, {"byteLength": 1, "uri": "local.bin"}],
        images=[{"uri": "tinta%20azul.png"}],
    )
    binary = chunk(b"BIN\0", b"\xff\xfeABC\0\0\0")
    assert model_resource_sizes("triangulo.GLB", glb(document, binary)) == {
        "local.bin": 1,
        "tinta azul.png": 1,
    }
    assert model_resource_sizes("vazio.glb", glb(gltf())) == {}
    assert model_resource_sizes("cena.glb", glb(gltf(images=[{"uri": "local.png"}]))) == {
        "local.png": 1
    }


@pytest.mark.parametrize(
    "uri",
    [
        None,
        True,
        {},
        [],
        "",
        ".",
        "..",
        "../other.bin",
        "a/b.png",
        "././a.png",
        r"a\b.png",
        "/files/a.png",
        "//server/path",
        "file:///local",
        "https://remote.invalid/texture",
        "blob:private",
        "C:drive",
        "a%2Fb",
        "a%5cb",
        "%252e%252e%252fhidden",
        "%2E%2e",
        "%00x",
        "%C0%AF",
        "%ff",
        "%",
        "bad%ZZ",
        "a.png?",
        "a.png?x=1",
        "a.png#frag",
        "a%23frag",
        "aa%3fbb",
        "a%3Ab",
        " a.png",
        "a.png%20",
        "a.png.",
        ".hidden",
        "a\nb",
        "a\tb",
        "a\ud800",
        "a<b",
        "a*b",
        "NUL.png",
        "COM1.log",
        "lpt¹",
        "CON .png",
        "Generation.json",
        "CENA.GLTF",
        "á" * 128,
        "data:",
        "data:image/png",
        "data:image/png,",
        "data:image/png;base64,YQ=",
        "data:image/png;base64,YR==",
        "data:image/png;base64,@@==",
        "data:image/png,%zz",
        "data:application/octet-stream;base64,YQ==",
        "data:image/png;base64,YQ==#fragment",
    ],
)
def test_invalid_image_references_are_never_silently_skipped(uri):
    rejected("cena.gltf", gltf(images=[{"uri": "ok.png"}, {"uri": uri}]))


@pytest.mark.parametrize(
    "filename",
    [
        "model.obj",
        "scene%20one.gltf",
        "../scene.gltf",
        r"folder\scene.gltf",
        "nUl.glb",
        "scene.gltf ",
        ".scene.gltf",
        "x:scene.gltf",
        "cena.gltf?request",
        "x" * 251 + ".gltf",
    ],
)
def test_entry_filename_must_be_a_safe_basename(filename):
    rejected(filename, gltf())


@pytest.mark.parametrize("other", ["FOTO.png", "foto.png", "fo%74o.png"])
def test_collisions_are_rejected_even_across_resource_types(other):
    rejected(
        "cena.gltf", gltf(buffers=[{"uri": "Foto.png", "byteLength": 1}], images=[{"uri": other}])
    )
    rejected("cena.gltf", gltf(images=[{"uri": "café.png"}, {"uri": "cafe\u0301.png"}]))


@pytest.mark.parametrize(
    "document",
    [
        b"",
        b"\xff",
        b"[]",
        b"{}",
        b"null",
        b"[" * 1500 + b"]" * 1500,
        b'{"asset":{"version":"2.0"},"images":[],"images":[]}',
        b'{"asset":{"version":"2.0"},"x":NaN}',
        b'{"asset":{"version":"2.0"},"x":1e9999}',
        gltf(asset={"version": "1.0"}),
        gltf(asset={"version": 2}),
        gltf(asset={"version": "2.0", "minVersion": "2.1"}),
        gltf(images=None),
        gltf(buffers={}),
        gltf(bufferViews="invalid"),
        gltf(images=[None]),
        gltf(images=[{}]),
        gltf(images=[{"bufferView": 0, "mimeType": "image/png"}]),
        gltf(buffers=[False]),
        gltf(buffers=[{"byteLength": 4}]),
        gltf(buffers=[{"byteLength": 0, "uri": "b"}]),
        gltf(buffers=[{"byteLength": True, "uri": "b"}]),
        gltf(buffers=[{"byteLength": 5, "uri": "data:application/octet-stream;base64,AA=="}]),
        gltf(buffers=[{"byteLength": 1, "uri": "data:image/webp;base64,AA=="}]),
    ],
)
def test_rejects_unreadable_or_ambiguous_documents(document):
    rejected("a.gltf", document)


@pytest.mark.parametrize(
    "image, view",
    [
        ({"bufferView": 0}, {"buffer": 0, "byteLength": 1}),
        (
            {"bufferView": 0, "mimeType": "image/png", "uri": "extra.png"},
            {"buffer": 0, "byteLength": 1},
        ),
        ({"bufferView": True, "mimeType": "image/png"}, {"buffer": 0, "byteLength": 1}),
        ({"bufferView": 0, "mimeType": "image/png"}, {"buffer": 1, "byteLength": 1}),
        (
            {"bufferView": 0, "mimeType": "image/png"},
            {"buffer": 0, "byteLength": 2, "byteOffset": 3},
        ),
    ],
)
def test_embedded_image_must_have_a_single_bounded_source(image, view):
    rejected(
        "a.gltf", gltf(buffers=[{"uri": "ok", "byteLength": 4}], bufferViews=[view], images=[image])
    )


def test_glb_rejects_inconsistent_headers_lengths_and_chunk_layouts():
    doc = gltf(buffers=[{"byteLength": 3}])
    binary = chunk(b"BIN\0", b"abc\0")
    good = glb(doc, binary)
    for data in (
        good[:11],
        good[:12],
        good[:-1],
        good + b"\0",
        b"fake" + good[4:],
        good[:4] + struct.pack("<I", 1) + good[8:],
        good[:12] + struct.pack("<I", 0xFFFFFFFF) + good[16:],
        good[:16] + b"BIN\0" + good[20:],
        glb(b"\xff", binary),
        glb(doc, b"x"),
        glb(doc, binary, binary),
        glb(doc, chunk(b"JSON", b"{}  ")),
        glb(doc, chunk(b"FAKE", b"abcd")),
        glb(doc, chunk(b"BIN\0", b"abc")),
        glb(doc, chunk(b"BIN\0", b"abcd")),
        glb(doc, chunk(b"BIN\0", b"abc\0\0\0\0\0")),
        glb(doc),
        glb(gltf(), binary),
        glb(gltf(buffers=[{"uri": "external.bin", "byteLength": 3}]), binary),
        glb(gltf(buffers=[{"byteLength": 5}]), binary),
        glb(gltf(buffers=[{"byteLength": 4}, {"byteLength": 2}]), binary),
    ):
        rejected("model.glb", data)


def test_distinct_names_must_fit_the_inventory():
    images = [{"uri": f"texture{index}.png"} for index in range(4094)]
    assert len(model_resource_sizes("scene.gltf", gltf(images=images))) == 4094
    rejected("scene.gltf", gltf(images=images + [{"uri": "extra.png"}]))

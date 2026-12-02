"""Read-only ECR OCI blob inspection with bounded, selected-source doubles."""

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[2] / "poc/devlake"


class RegistryImageTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE)))
        import s09_registry_image

        self.image = s09_registry_image
        self.revision = "a" * 40
        self.schema = "b" * 64
        self.component = "api"
        self.region = "us-east-1"
        self.content = (b'{"os":"linux"}', b"base-layer", b"component-layer")
        self.descriptors = [
            {
                "digest": "sha256:" + hashlib.sha256(content).hexdigest(),
                "size": len(content),
            }
            for content in self.content
        ]
        self.manifest = {
            "schemaVersion": 2,
            "config": self.descriptors[0],
            "layers": self.descriptors[1:],
        }
        self.raw = json.dumps(self.manifest, separators=(",", ":"))
        self.receipt = {
            "image_digest": "sha256:" + hashlib.sha256(self.raw.encode()).hexdigest(),
            "schema_sha256": self.schema,
        }
        self.queries = []

    def broker(self, label, *args):
        self.assertEqual(label, "selected-observer")
        self.assertEqual(args[:3], ("aws", "ecr", "get-download-url-for-layer"))
        self.assertEqual(args[args.index("--repository-name") + 1], "devlake-poc/api")
        digest = args[args.index("--layer-digest") + 1]
        self.queries.append(digest)
        return json.dumps(
            {
                "layerDigest": digest,
                "downloadUrl": "https://prod-test.s3.us-east-1.amazonaws.com/blob?X-Amz-Signature=secret",
            }
        )

    def download(self, url, destination, size, region):
        self.assertEqual(region, self.region)
        self.assertTrue(url.startswith("https://prod-test.s3.us-east-1.amazonaws.com/"))
        selected = next(
            content
            for descriptor, content in zip(self.descriptors, self.content, strict=True)
            if descriptor["digest"][7:] == destination.name
        )
        self.assertEqual(size, len(selected))
        destination.write_bytes(selected)

    def inspect(self, broker=None, download=None):
        return self.image.inspect(
            self.raw,
            self.manifest,
            self.receipt,
            self.revision,
            "selected-observer",
            self.region,
            self.component,
            broker or self.broker,
            download or self.download,
        )

    def test_downloaded_config_and_layers_enter_real_content_inspector(self):
        def validate_layout(layout, digest, revision, component):
            self.assertEqual(
                (digest, revision, component),
                (self.receipt["image_digest"], self.revision, self.component),
            )
            index = json.loads((layout / "index.json").read_text())
            self.assertEqual(index["manifests"][0]["digest"], digest)
            self.assertEqual(
                (layout / "blobs/sha256" / digest[7:]).read_text(), self.raw
            )
            for descriptor, content in zip(self.descriptors, self.content, strict=True):
                self.assertEqual(self.image.publish.blob(layout, descriptor), content)
            return self.schema

        with patch.object(
            self.image.publish, "inspect", side_effect=validate_layout
        ) as inspected:
            result = self.inspect()
        inspected.assert_called_once()
        self.assertEqual(len(self.queries), 3)
        self.assertEqual(result["scope"], "independent-ecr-oci-content-inspection")
        self.assertEqual(result["image_digest"], self.receipt["image_digest"])

    def test_mismatched_blob_refuses_before_content_inspection(self):
        def wrong_content(url, destination, size, region):
            destination.write_bytes(b"x" * size)

        with patch.object(self.image.publish, "inspect") as inspected:
            with self.assertRaisesRegex(ValueError, "blob digest differs"):
                self.inspect(download=wrong_content)
            inspected.assert_not_called()

    def test_wrong_layer_source_and_unbounded_descriptor_refuse(self):
        def foreign(label, *args):
            response = json.loads(self.broker(label, *args))
            response["layerDigest"] = "sha256:" + "c" * 64
            return json.dumps(response)

        with self.assertRaisesRegex(ValueError, "blob source differs"):
            self.inspect(broker=foreign)
        self.assertEqual(len(self.queries), 1)
        self.descriptors[0]["size"] = self.image.MAX_CONFIG + 1
        self.queries.clear()
        with self.assertRaisesRegex(ValueError, "bounded OCI inspection"):
            self.inspect()
        self.assertEqual(self.queries, [])

    def test_layer_url_requires_regional_https_s3_without_leaking_query(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "blob"
            for url in (
                "http://prod-test.s3.us-east-1.amazonaws.com/blob?secret=1",
                "https://127.0.0.1/blob?secret=1",
                "https://prod-test.s3.us-west-2.amazonaws.com/blob?secret=1",
                "https://prod-test.s3.us-east-1.amazonaws.com:123/blob?secret=1",
            ):
                with (
                    self.subTest(url=url),
                    patch.object(
                        self.image.http.client, "HTTPSConnection"
                    ) as connection,
                ):
                    with self.assertRaisesRegex(ValueError, "untrusted") as error:
                        self.image._download(url, output, 1, self.region)
                    connection.assert_not_called()
                    self.assertNotIn("secret=1", str(error.exception))

    def test_regional_s3_layer_stream_is_bounded_and_closed(self):
        class Response:
            status = 200

            def __init__(self):
                self.content = b"blob"

            def getheader(self, name):
                return "4" if name == "Content-Length" else None

            def read(self, length):
                result, self.content = self.content[:length], self.content[length:]
                return result

        class Connection:
            def __init__(self):
                self.closed = False
                self.path = None

            def request(self, method, path):
                self.path = (method, path)

            def getresponse(self):
                return Response()

            def close(self):
                self.closed = True

        connection = Connection()
        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.object(
                self.image.http.client, "HTTPSConnection", return_value=connection
            ),
        ):
            output = Path(temporary) / "blob"
            self.image._download(
                "https://prod-test.s3.us-east-1.amazonaws.com/blob?X-Amz-Signature=secret",
                output,
                4,
                self.region,
            )
            self.assertEqual(output.read_bytes(), b"blob")
        self.assertTrue(connection.closed)
        self.assertEqual(connection.path, ("GET", "/blob?X-Amz-Signature=secret"))

    def test_registry_redirect_refuses_without_following_signed_url(self):
        class Redirect:
            status = 302

            def getheader(self, name):
                return None

        class Connection:
            def __init__(self):
                self.paths = []

            def request(self, method, path):
                self.paths.append(path)

            def getresponse(self):
                return Redirect()

            def close(self):
                pass

        connection = Connection()
        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.object(
                self.image.http.client, "HTTPSConnection", return_value=connection
            ),
            self.assertRaisesRegex(ValueError, "unavailable or untrusted"),
        ):
            self.image._download(
                "https://prod-test.s3.us-east-1.amazonaws.com/blob?X-Amz-Signature=secret",
                Path(temporary) / "blob",
                1,
                self.region,
            )
        self.assertEqual(len(connection.paths), 1)
        self.assertTrue(connection.paths[0].startswith("/blob?"))


if __name__ == "__main__":
    unittest.main()

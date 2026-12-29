import io
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image
from attendance_app.models import decode_image, DynamicGallery, ModelBundle
from attendance_app.enrollment import EnrollmentImageError, MODEL_SHA256, PREPROCESSING_ID


class ModelAdapterTests(unittest.TestCase):
    def image(self, size=(64, 64), format="PNG"):
        output = io.BytesIO()
        Image.new("RGB", size, (255, 2, 3)).save(output, format=format)
        return output.getvalue()

    def gallery(self, identities):
        return {"schema_version": 1, "model_sha256": MODEL_SHA256,
                "preprocessing_id": PREPROCESSING_ID, "dimensions": 512, "identities": identities}

    def test_decode_bgr_contiguous_and_shape(self):
        result = decode_image(self.image())
        self.assertEqual(result.shape, (64, 64, 3))
        self.assertEqual(result.dtype, np.uint8)
        self.assertEqual(result[0, 0].tolist(), [3, 2, 255])
        self.assertTrue(result.flags.c_contiguous)

    def test_decode_limits_and_unsupported_formats(self):
        for value in (b"", b"fake", b"x"*(2*1024*1024+1), self.image((63, 64)),
                      self.image((4097, 64)), self.image(format="GIF")):
            with self.assertRaises(ValueError):
                decode_image(value)

    def test_gallery_contract_ids_vectors_and_empty(self):
        identity = "a" * 32
        gallery = DynamicGallery(self.gallery({identity: [1.] + [0.] * 511}))
        result = gallery.match(np.array([1.] + [0.] * 511), .5, 0)
        self.assertEqual(result["identity"], identity)
        self.assertTrue(result["recognition_ok"])
        self.assertFalse(DynamicGallery(self.gallery({})).match([1.]*512, .5, 0)["recognition_ok"])
        for bad in ({"NV001": [1.] * 512}, {identity: [0.]*512}, {identity: [1.]*511}, {identity: [float("nan")]*512}):
            with self.assertRaises(ValueError):
                DynamicGallery(self.gallery(bad))
        with self.assertRaises(ValueError):
            DynamicGallery({**self.gallery({}), "model_sha256": "wrong"})

    def test_invalid_upload_rejected_before_model_load(self):
        bundle = ModelBundle("not-a-model-directory")
        with patch.object(bundle, "verify") as verify:
            with self.assertRaises(EnrollmentImageError) as failure:
                bundle.extract(b"bad image")
            self.assertEqual(failure.exception.code, "IMAGE_INVALID")
            verify.assert_not_called()


if __name__ == "__main__":
    unittest.main()

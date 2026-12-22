import json
import os
import unittest
from importlib import import_module
from unittest import mock

from micro_cc.models import catalog
from micro_cc.models.provider_shapes.try_provider import FILES, blocks_from, filled, request_for


@mock.patch.object(catalog, "MODELS", catalog._BUILTIN_MODELS)
@mock.patch.dict(os.environ, {"OLLAMA_NUM_CTX": "", "OLLAMA_MAX_OUTPUT": ""})
class TestProviderShapes(unittest.TestCase):
    def shapes(self):
        return [import_module(f"micro_cc.models.provider_shapes.{f}") for f in FILES]

    def test_every_provider_has_a_file(self):
        with open(catalog.PACKAGED_PATH) as f:
            packaged = set(json.load(f)["providers"])
        self.assertEqual({s.PROVIDER for s in self.shapes()}, packaged)

    def test_sent(self):
        for s in self.shapes():
            with self.subTest(provider=s.PROVIDER):
                self.assertEqual(request_for(s.PROVIDER, s.MODEL), s.OUT)

    def test_received(self):
        for s in self.shapes():
            for name, case in s.CASES.items():
                with self.subTest(provider=s.PROVIDER, case=name):
                    got = [filled(b) for b in blocks_from(case, s.PROVIDER, s.MODEL)]
                    self.assertEqual(got, [filled(b) for b in case["blocks"]])

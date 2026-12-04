"""Public model boundary contract; no private graph-node assertions."""
import json
import os
import unittest
from unittest.mock import patch

from app.design_provider import ModelFailure, OpenAICompatibleProvider, ModelProposal


class ProviderContract(unittest.TestCase):
    def test_absent_configuration_is_explicit(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ModelFailure) as error:
                OpenAICompatibleProvider.from_environment()
        self.assertEqual(error.exception.code, 'model_not_configured')

    def test_response_contract_rejects_ambiguous_or_executable_output(self):
        for raw in ({'plan': {}, 'questions': ['哪张表？']}, {'plan': {}, 'sql': 'drop table x'},
                    {'questions': []}, {'questions': ['x' * 501]}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                ModelProposal.model_validate(raw)
        self.assertEqual(ModelProposal.model_validate({'questions': ['请指定目标表']}).questions, ['请指定目标表'])


if __name__ == '__main__':
    unittest.main()

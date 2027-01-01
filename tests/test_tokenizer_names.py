"""Model names under tokenizer and generated values with the same separators."""
import base64
import random
import string
import unittest

import tests_support  # noqa: F401  (puts plugin/ on sys.path)
from foreman import detector


CONFIG = "app/config.py"
TEST = "tests/test_model.py"
SPLIT_VALUE = "Xk7Rt" + "QpLmZ" + "-" + "Wq9Bn" + "VcYhD"
NAMES = (
    "cl100k_base",
    "o200k_harmony",
    "p50k_base",
    "r50k_base",
    "p50k_edit",
    "meta-llama/Llama-3.1-8B",
    "meta-llama/Meta-Llama-3.1-405B-Instruct-FP8",
    "microsoft/layoutlmv3-base",
    "HuggingFaceH4/zephyr-7b-beta",
    "mistralai/Mixtral-8x7B-v0.1",
    "mistralai/Mixtral-8x22B-Instruct-v0.1",
    "cognitivecomputations/Dolphin3.0-Llama3.1-8B",
    "deepseek-ai/DeepSeek-R1-Distill-Qwen-32B",
    "Qwen/Qwen3-Coder-480B-A35B-Instruct-1M",
    "sentence-transformers/all-MiniLM-L6-v2",
    "BAAI/bge-reranker-v2-m3",
    "TheBloke/Llama-2-13B-chat-GGUF",
    "NousResearch/Hermes-3-Llama-3.1-70B",
    "EleutherAI/gpt-neox-20b",
    "01-ai/Yi-34B-200K",
    "tiiuae/falcon-7b",
    "google/flan-t5-xxl",
    "HuggingFaceTB/SmolLM2-1.7B-Instruct",
    "nvidia/Llama-3_3-Nemotron-Super-49B-v1",
    "stabilityai/stablelm-2-zephyr-1_6b",
    "Mixtral-8x7B-v0.1",
    "HuggingFaceTB/SmolLM2-135M",
    "Qwen/Qwen3-30B-A3B",
    "OpenGVLab/InternVL2_5-8B",
)


def assignment(value, key="tokenizer"):
    return '+%s = "%s"' % (key, value)


def generated(rng, size, groups):
    if groups:
        alphabet = string.ascii_letters + string.digits
        return "-".join("".join(rng.choices(alphabet, k=size)) for _ in range(groups))
    while True:
        value = base64.urlsafe_b64encode(rng.randbytes(size * 3 // 4)).decode("ascii")
        if "-" in value or "_" in value:
            return value


class TokenizerNames(unittest.TestCase):
    def test_model_names(self):
        for name in NAMES:
            for path in (CONFIG, TEST):
                self.assertFalse(detector.has_secret(assignment(name), path), (name, path))
            self.assertFalse(detector.has_secret("+tok" + "enizer: " + name, "app/config.yaml"), name)

    def test_only_the_tokenizer_key_and_only_its_own_value(self):
        name = "meta-llama/Llama-3.1-8B"
        for path in (CONFIG, TEST):
            for key in ("token", "api_key", "my_tokenizer", "tokenizer_key"):
                self.assertTrue(detector.has_secret(assignment(name, key), path), (key, path))
            line = assignment(name) + ", " + assignment(SPLIT_VALUE, "token")[1:]
            self.assertTrue(detector.has_secret(line, path))
            self.assertEqual(detector._secret_values(line, path), {SPLIT_VALUE})

    def test_the_key_in_capitals_and_a_long_piece(self):
        for path in (CONFIG, TEST):
            self.assertFalse(detector.has_secret(assignment("meta-llama/Llama-3.1-8B", "TOKENIZER"), path))
        self.assertTrue(detector.has_secret(assignment("org/" + "QWERTYUIOP" * 2), CONFIG))

    def test_a_setting_inside_tokenizer_is_not_a_models_name(self):
        for line, path in (("+tokenizer.key: Horse-Staple-52", "app/config.yaml"),
                           ("+tokenizer.auth=HFRJ-25ZS-" + "ODDN-I1IR", "app/app.properties")):
            self.assertTrue(detector.has_secret(line, path), line)
        self.assertFalse(detector.has_secret("+model.tokenizer: Qwen/Qwen3-30B-A3B", "app/config.yaml"))

    def test_generated_values(self):
        mixed = "aB3dE5" + "fG7hI9" + "jK1lM3" + "nO5pQ7"
        for value in (mixed, "org/" + mixed, SPLIT_VALUE,
                      "openai/" + "sk-" + "ABCdef" + "123456", "sk_" + "live_" + "AbCdEf" + "Gh1234"):
            for path in (CONFIG, TEST):
                self.assertTrue(detector.has_secret(assignment(value), path), (value, path))
        self.assertTrue(detector.has_secret(assignment("12345" + "_" + "67890"), CONFIG))
        # Fixtures have always needed a digit to count as generated.
        letters = "aBcDeFgH" + "iJkLmNoP" + "_" + "qRsTuVwX" + "yZaBcDeF"
        self.assertTrue(detector.has_secret(assignment(letters), CONFIG))
        self.assertFalse(detector.has_secret(assignment(letters), TEST))

    def test_short_token_prefixes_at_each_component(self):
        for prefix in ("AKIA", "ghp_", "github_pat_", "sk-", "xoxb-", "AIza", "sk_live_", "rk_live_",
                       "glpat-", "glrt-", "gldt-", "glptt-", "npm_", "sb_secret_", "whsec_", "xapp-1-"):
            for owner in ("", "org/", "org/sub/"):
                value = owner + prefix + "Model" + "Version" + "42"
                for path in (CONFIG, TEST):
                    self.assertTrue(detector.has_secret(assignment(value), path), (prefix, owner, path))
        # The original lowercase spelling still passes, even with a short prefix.
        self.assertFalse(detector.has_secret(assignment("sk-" + "lowercase"), CONFIG))

    def test_generated_values_with_separators(self):
        rng = random.Random(42)
        count = 2000
        for size, groups in ((24, 0), (32, 0), (40, 0), (8, 2), (10, 2), (8, 3), (10, 3)):
            with self.subTest(size=size, groups=groups):
                passed = tested = missed = 0
                for _ in range(count):
                    value = generated(rng, size, groups)
                    line = assignment(value)
                    passed += not detector.has_secret(line, CONFIG)
                    # In fixtures only count values that would trigger the ordinary token rule.
                    if detector.has_secret(assignment(value, "token"), TEST):
                        tested += 1
                        missed += not detector.has_secret(line, TEST)
                self.assertLessEqual(passed * 100, count)
                self.assertGreater(tested, 0)
                self.assertLessEqual(missed * 100, tested)


if __name__ == "__main__":
    unittest.main()

"""The SVM switches a fuzz run sees, and that the pytest plugin resets them
before the next test.

- `sigverify` is off in every test (the plugin's default); a harness turns it
  back on in `pre_sequence`, and that holds for the whole run.
- `transaction_history` is off inside `FuzzTest.run` unless passed `True`.
- Before the next test the plugin restores `sigverify=False` and
  `transaction_history=True`, whatever the previous test set.

Runs the inner suite with pytester so the "next test" is a real separate test,
independent of this module's own ordering. No program is needed: the flows only
record the switches they see.
"""
import pytest

pytest_plugins = ["pytester"]

INNER = '''
from wake_sol import FuzzTest, flow, svm

seen = []


class Probe(FuzzTest):
    @flow()
    def record(self):
        seen.append((svm.sigverify, svm.transaction_history))


class SigningProbe(Probe):
    def pre_sequence(self):
        svm.sigverify = True


def test_1_defaults():
    assert svm.sigverify is False
    seen.clear()
    Probe.run(2, 3)
    assert seen and set(seen) == {(False, False)}


def test_2_real_signing_in_pre_sequence():
    assert svm.transaction_history is True  # test_1 left it False; the plugin restored it
    seen.clear()
    SigningProbe.run(2, 3, transaction_history=True)
    assert seen and set(seen) == {(True, True)}


def test_3_plugin_restored():
    assert svm.sigverify is False
    assert svm.transaction_history is True
'''


def test_switches_in_fuzz_runs_and_plugin_reset(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_inner=INNER)
    res = pytester.runpytest("-q")
    res.assert_outcomes(passed=3)

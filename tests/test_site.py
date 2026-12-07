"""site.toml handling (scripts/site.py) and the patched local_build.sh reading it."""
import importlib.util
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("site_cfg", ROOT / "scripts" / "site.py")
site = importlib.util.module_from_spec(spec)
spec.loader.exec_module(site)

MINIMAL = textwrap.dedent("""\
    name = "pdx"
    label = "pdx"
    [[targets]]
    env = "RAK_4631_repeater_unified_lora_ota"
    """)


def write(text):
    d = tempfile.mkdtemp()
    p = Path(d) / "site.toml"
    p.write_text(text)
    return p


class Validate(unittest.TestCase):
    def test_shipped_site_toml_is_valid(self):
        s = site.load(ROOT / "site.toml")
        self.assertEqual(s["label"], "hz")

    def test_minimal_site_is_valid(self):
        site.load(write(MINIMAL))

    def problems(self, text):
        with self.assertRaises(site.SiteError) as e:
            site.load(write(text))
        return str(e.exception)

    def test_label_required_and_lowercase_letters(self):
        self.assertIn("label: required", self.problems(MINIMAL.replace('label = "pdx"\n', "")))
        self.assertIn("label:", self.problems(MINIMAL.replace('label = "pdx"', 'label = "PDX"')))
        self.assertIn("label:", self.problems(MINIMAL.replace('label = "pdx"', 'label = "toolonglabel"')))
        self.assertIn("label:", self.problems(MINIMAL.replace('label = "pdx"', 'label = "p1"')))

    def test_name_required(self):
        self.assertIn("name: required", self.problems(MINIMAL.replace('name = "pdx"\n', "")))

    def test_targets_required_and_unique(self):
        self.assertIn("targets:", self.problems('name = "a"\nlabel = "a"\n'))
        self.assertIn("listed twice", self.problems(MINIMAL + '[[targets]]\nenv = "RAK_4631_repeater_unified_lora_ota"\n'))

    def test_radio_needs_all_four_whole_numbers_except_freq(self):
        self.assertIn("radio: needs exactly", self.problems(MINIMAL + "[radio]\nfreq = 915.0\n"))
        self.assertIn("radio.sf", self.problems(MINIMAL + "[radio]\nfreq = 915.0\nbw = 250\nsf = 10.5\ncr = 5\n"))

    def test_flags_must_be_define_or_undefine(self):
        self.assertIn("flags", self.problems(MINIMAL + 'flags = ["-DOK=1", "; rm -rf /"]\n'))

    def test_unknown_settings_are_reported(self):
        self.assertIn("unknown setting 'lable'", self.problems(MINIMAL + 'lable = "x"\n'))

    def test_bad_toml_is_a_site_error(self):
        self.assertIn("site.toml", self.problems("name = \n"))


class BuildEnv(unittest.TestCase):
    def test_hazelwood_env_matches_the_old_hardcoded_flags(self):
        s = site.load(ROOT / "site.toml")
        rak = site.build_env(s, "RAK_4631_repeater_unified_lora_ota")
        self.assertEqual(rak["LOCAL_RADIO_FLAGS"], "-DLORA_FREQ=919.5 -DLORA_BW=500 -DLORA_SF=10 -DLORA_CR=5")
        self.assertEqual(rak["LOCAL_PROFILE"], "default")
        self.assertIn("-UENV_INCLUDE_VL53L0X", rak["LOCAL_TARGET_FLAGS"])
        self.assertIn("radio2.kiss.usb", rak["MESHCORE_LOCAL_OMIT_CAPABILITIES"])
        heltec = site.build_env(s, "Heltec_v3_companion_radio_full_nomqtt")
        self.assertEqual(heltec["LOCAL_COMPANION_FLAGS"], "-DBLE_PIN_CODE=123456")
        self.assertNotIn("LOCAL_TARGET_FLAGS", heltec)

    def test_minimal_site_keeps_upstream_radio_and_profile(self):
        env = site.build_env(site.load(write(MINIMAL)), "RAK_4631_repeater_unified_lora_ota")
        self.assertEqual(env, {"LOCAL_FW_NAME": "pdx", "LOCAL_FW_LABEL": "pdx"})


@unittest.skipUnless(shutil.which("git"), "needs git")
class Wrapper(unittest.TestCase):
    """Runs local_build.sh from patches/ with a stub build.sh."""

    @classmethod
    def setUpClass(cls):
        cls.repo = Path(tempfile.mkdtemp())
        git = lambda *a: subprocess.run(["git", "-C", cls.repo, *a], check=True, capture_output=True)
        git("init", "-q")
        for patch in sorted((ROOT / "patches").glob("*.patch")):
            git("apply", "--include=local_build.sh", "--include=local_version.py", str(patch))
        (cls.repo / "examples/simple_repeater").mkdir(parents=True)
        (cls.repo / "examples/simple_repeater/MyMesh.h").write_text('  #define FIRMWARE_VERSION "v1.19.0"\n')
        (cls.repo / "build.sh").write_text(
            'echo "FLAGS=$PLATFORMIO_BUILD_FLAGS"\necho "ARGS=$*"\n'
            'echo "OMIT=$MESHCORE_LOCAL_OMIT_CAPABILITIES"\n')
        git("add", "-A")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
        git("tag", "v1.19.0.1")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "upstream", "--allow-empty")
        cls.base = subprocess.run(["git", "-C", cls.repo, "rev-parse", "HEAD"],
                                  check=True, capture_output=True, text=True).stdout.strip()

    def run_wrapper(self, site_text, target):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LOCAL_", "MESHCORE_LOCAL_", "PLATFORMIO_"))}
        env.update(site.build_env(site.load(write(site_text)), target))
        env.update(OUTPUT_DIR=tempfile.mkdtemp(), LOCAL_FW_UPSTREAM_REF=self.base)
        r = subprocess.run(["sh", "local_build.sh", "build-firmware", target], cwd=self.repo,
                           env=env, capture_output=True, text=True)
        return r.returncode, r.stdout + r.stderr

    def test_site_label_and_name_in_version(self):
        code, out = self.run_wrapper(MINIMAL, "RAK_4631_repeater_unified_lora_ota")
        self.assertEqual(code, 0, out)
        self.assertIn("Local firmware version: v1.19.0.1-pdx.1.0", out)
        self.assertNotIn("hz", out.replace("-pdx", ""))

    def test_no_radio_or_profile_keeps_upstream_defaults(self):
        code, out = self.run_wrapper(MINIMAL, "RAK_4631_repeater_unified_lora_ota")
        self.assertIn("FLAGS=\n", out)
        self.assertIn("ARGS=build-firmware RAK_4631_repeater_unified_lora_ota\n", out)

    def test_hazelwood_site(self):
        code, out = self.run_wrapper((ROOT / "site.toml").read_text(), "RAK_4631_repeater_unified_lora_ota")
        self.assertEqual(code, 0, out)
        self.assertIn("Local firmware version: v1.19.0.1-hz.1.0", out)
        self.assertIn("ARGS=build-firmware RAK_4631_repeater_unified_lora_ota --radio-preset target --profile default", out)
        self.assertIn("FLAGS=-DLORA_FREQ=919.5 -DLORA_BW=500 -DLORA_SF=10 -DLORA_CR=5 -UDISPLAY_CLASS", out)
        self.assertNotIn("BLE_PIN_CODE", out)
        self.assertIn("OMIT=bridge.rs232,", out)

    def test_companion_flags_only_on_companions(self):
        code, out = self.run_wrapper((ROOT / "site.toml").read_text(), "Heltec_v3_companion_radio_full_nomqtt")
        self.assertIn("FLAGS=-DLORA_FREQ=919.5 -DLORA_BW=500 -DLORA_SF=10 -DLORA_CR=5 -DBLE_PIN_CODE=123456\n", out)

    def test_missing_label_refuses_to_build(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LOCAL_", "MESHCORE_LOCAL_"))}
        env.update(LOCAL_FW_NAME="x", LOCAL_FW_UPSTREAM_REF=self.base)
        r = subprocess.run(["sh", "local_build.sh", "build-firmware", "X"], cwd=self.repo,
                           env=env, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("LOCAL_FW_LABEL", r.stderr)
        self.assertNotIn("ARGS=", r.stdout)

    def test_bad_label_refuses_to_build(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LOCAL_", "MESHCORE_LOCAL_"))}
        env.update(LOCAL_FW_NAME="x", LOCAL_FW_LABEL="Bad-1", LOCAL_FW_UPSTREAM_REF=self.base)
        r = subprocess.run(["sh", "local_build.sh", "build-firmware", "X"], cwd=self.repo,
                           env=env, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("1-8 lowercase letters", r.stderr)


if __name__ == "__main__":
    unittest.main()

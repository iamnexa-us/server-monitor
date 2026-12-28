import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
import importlib.util
spec = importlib.util.spec_from_file_location("smw", Path(__file__).parent.parent / "server-monitor-win.py")
smw = importlib.util.module_from_spec(spec); spec.loader.exec_module(smw)

NETSTAT = """
Active Connections
  Proto  Local Address          Foreign Address        State           PID
  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING       1234
  TCP    127.0.0.1:42000        0.0.0.0:0              LISTENING       5678
  TCP    192.168.0.80:3389      192.168.0.1:50000      ESTABLISHED     999
  UDP    0.0.0.0:5353           *:*                                    2222
  TCP    [::]:445               [::]:0                 LISTENING       4
"""
SC = "SERVICE_NAME: Spooler\n        STATE              : 4  RUNNING\n"
SMI = "37, 12000, 24576, 61\n0, 500, 16384, 45\n"

class Parsers(unittest.TestCase):
    def test_netstat(self):
        p = smw.parse_netstat(NETSTAT)
        ports = {(x["port"], x["scope"]) for x in p}
        self.assertIn((135, "net"), ports); self.assertIn((42000, "local"), ports)
        self.assertIn((445, "net"), ports); self.assertNotIn(3389, [x["port"] for x in p])
    def test_sc(self): self.assertEqual(smw.parse_sc_query(SC), "running")
    def test_smi(self):
        g = smw.parse_nvidia_smi(SMI); self.assertEqual(len(g), 2); self.assertEqual(g[0]["temp_c"], 61)
    def test_live_probes(self):
        self.assertIsNotNone(smw.probe_ram()["used_pct"])
        self.assertGreaterEqual(smw.probe_cpu(0.05), 0)
        self.assertGreater(smw.probe_uptime_s(), 0)
        self.assertTrue(smw.probe_disk(["/"])[0]["free_gb"] > 0)
    def test_run_checks_default(self):
        fails, notes = smw.run_checks(smw.DEFAULT_CFG)
        self.assertIsInstance(fails, list); self.assertTrue(notes)

if __name__ == "__main__":
    unittest.main(verbosity=2)

class CliPadraoMax(unittest.TestCase):
    def test_schtasks_parse(self):
        self.assertEqual(smw.parse_schtasks("TaskName: x\nStatus: Ready\n"), "ready")
        self.assertIsNone(smw.parse_schtasks("nada"))
    def test_extract_version(self):
        self.assertEqual(smw.extract_version('[{"tag_name":"v0.63.0"}]'), "0.63.0")
        self.assertEqual(smw.extract_version("# server-monitor v0.62.1 pronto"), "0.62.1")
        self.assertIsNone(smw.extract_version("sem versao"))
    def test_update_offline(self):
        def boom(url): raise OSError("sem rede")
        self.assertEqual(smw.cmd_update(fetcher=boom), 3)
    def test_update_newer_and_current(self):
        self.assertEqual(smw.cmd_update(fetcher=lambda u: '[{"tag_name":"v9.9.9"}]'), 10)
        self.assertEqual(smw.cmd_update(fetcher=lambda u: '[{"tag_name":"v0.62.1"}]'), 0)
    def test_main_version_validate(self):
        self.assertEqual(smw.main(["version"]), 0)
        self.assertEqual(smw.main(["validate"]), 0)

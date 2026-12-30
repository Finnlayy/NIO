import json
import tempfile
import unittest
from pathlib import Path

from build import generate
from nio_adapter import allowed, run


class PluginTests(unittest.TestCase):
    def test_ten_independent_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            generate(root)
            manifests=list(root.glob('astra-*/plugin.json'))
            self.assertEqual(len(manifests),10)
            for f in manifests:
                self.assertEqual(json.loads(f.read_text())['version'],'0.1.0')
                self.assertEqual(len(list((f.parent/'skills').glob('*/SKILL.md'))),1)

    def test_adapter_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'protocol').mkdir()
            (root/'limbs').mkdir()
            (root/'protocol'/'operations.json').write_text(json.dumps({'operations':{
                'sys.echo':{'risk':'none','requires_elevation':'none','implemented_by':['echo']},
                'trading.backtest_run':{'risk':'write','requires_elevation':'none','implemented_by':['trading']}}}))
            (root/'limbs'/'registry.json').write_text(json.dumps({'limbs':{
                'echo':{'status':'active','operations':['sys.echo']},
                'trading':{'status':'active','operations':['trading.backtest_run']}}}))
            self.assertEqual(list(allowed(root)),['sys.echo'])
            with self.assertRaises(ValueError):
                run(root,'trading.backtest_run',{},'trade!')

if __name__=='__main__':
    unittest.main()

import unittest
from vram_core import Readings, pci_key, validate_sample

class VramTest(unittest.TestCase):
    def setUp(self):
        self.inventory = [{'pci':'0000:62:00.0','id':'gpu-a'}, {'pci':'0000:ba:00.0','id':'gpu-b'}]
        self.rows = [{'pci':g['pci'], 'ok':True, 'modules':[{'id':i,'temp':20+i*2} for i in range(32)]} for g in self.inventory]
    def test_max_all_modules(self):
        self.rows[0]['modules'][17]['temp']=100
        self.assertEqual(validate_sample(self.rows, self.inventory)['gpu-a']['maximum'],100)
    def test_reordered_results_use_pci(self):
        self.rows[0]['modules'][4]['temp']=100
        self.assertEqual(validate_sample(self.rows[::-1],self.inventory)['gpu-a']['maximum'],100)
    def test_missing_module_not_underestimated(self):
        self.rows[0]['modules'].pop()
        self.assertNotIn('gpu-a',validate_sample(self.rows,self.inventory))
    def test_duplicate_module_rejected(self):
        self.rows[0]['modules'][3]['id']=2
        self.assertNotIn('gpu-a',validate_sample(self.rows,self.inventory))
    def test_bad_values_rejected(self):
        for value in [float('nan'),float('inf'),121,-21,True,'40']:
            self.rows[0]['modules'][3]['temp']=value
            self.assertNotIn('gpu-a',validate_sample(self.rows,self.inventory))
    def test_failed_gpu_and_missing_gpu(self):
        self.rows[0]['ok']=False
        self.assertEqual(validate_sample(self.rows[:1],self.inventory),{})
    def test_duplicate_pci_rejected(self):
        with self.assertRaises(ValueError):validate_sample(self.rows*2,self.inventory)
    def test_pci_normalization(self):
        self.assertEqual(pci_key('00000000:BA:00.0'),'0000:ba:00.0')
        with self.assertRaises(ValueError):pci_key('bogus')
    def test_stale_and_failure_clear(self):
        clock=[0]
        r=Readings(lambda:clock[0]);self.assertEqual(r.current(),{})
        r.replace({'gpu-a':42});clock[0]=12;self.assertTrue(r.current())
        clock[0]=12.01;self.assertEqual(r.current(),{})
        r.replace({'gpu-a':42});r.replace({});self.assertEqual(r.current(),{})
if __name__=='__main__':unittest.main()

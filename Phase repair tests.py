import unittest
from types import SimpleNamespace
import windmil_modify as m

def row(name, typ, phase, parent='ROOT'):
    r=['']*64
    m.fields(r,{1:name,2:typ,3:phase,4:parent})
    return r

def model(*rows):
    x=SimpleNamespace(rows=list(rows),by_name={m.key(r[0]):r for r in rows},allow_phase_warnings=True)
    x.parent=lambda r: x.by_name.get(m.key(r[3]))
    x.reorder=lambda: None
    x.phase_parents=lambda r: {}
    return x

class PhasingTests(unittest.TestCase):
    def test_chain(self):
        p=row('P','9','4'); a=row('A','1','3','P'); b=row('B','3','3','A')
        result=m.check_phasing(model(p,a,b),repair=True)
        self.assertEqual((a[2],b[2]),('1','1'))
        self.assertEqual(len(result['repairs']),2)
    def test_two_phase(self):
        p=row('P','9','4'); a=row('A','1','6','P')
        m.check_phasing(model(p,a),repair=True)
        self.assertEqual(a[2],'4')
    def test_disconnect_unsafe(self):
        p=row('P','9','4'); a=row('A','6','3','P'); b=row('B','1','3','A')
        result=m.check_phasing(model(p,a,b),repair=True)
        self.assertEqual((a[3],a[50],b[3]),('ROOT','','A'))
        self.assertEqual(len(result['disconnections']),1)
    def test_check_only(self):
        p=row('P','9','4'); a=row('A','1','3','P')
        result=m.check_phasing(model(p,a))
        self.assertEqual(a[2],'3')
        self.assertEqual(len(result['findings']),1)

if __name__=='__main__': unittest.main()

from pathlib import Path
import sys,json,unittest,tempfile
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from screener import server

class Review(unittest.TestCase):
    def test_bad_symlink(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t)
            (p/"gone").symlink_to(p/"missing")
            self.assertEqual(server._list_runs(p),[])

    def test_relocation_requires_manifest_and_matching_size(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t)
            dest=p/"AB优选"
            dest.mkdir()
            f=dest/"a.mp4"
            f.write_bytes(b"a"*1048576)
            it={"abs_path":str(p/f.name),"file":f.name,"size_mb":1}
            man=p/"ab_folder_manifest.json"
            self.assertEqual(server.resolve_original(it,p),p/f.name)
            man.write_text(json.dumps(dict(target_dir=str(dest),items=[dict(file=f.name,new_path=str(f),size_mb=1)])))
            self.assertEqual(server.resolve_original(it,p),f)
            f.write_bytes(b"short")
            self.assertEqual(server.resolve_original(it,p),p/f.name)

    def test_replaced_snapshot_refreshes(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t)/"raw_decisions.json"
            def save(value):
                tmp=p.with_suffix(".tmp")
                tmp.write_text(json.dumps(dict(items=[dict(clip_id=value)])))
                tmp.replace(p)
            save("a")
            self.assertIn("a",server._snapshot(p)[1])
            save("b")
            self.assertNotIn("a",server._snapshot(p)[1])
            self.assertIn("b",server._snapshot(p)[1])

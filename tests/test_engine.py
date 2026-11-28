import tempfile,unittest
from pathlib import Path
from universal_backup.engine import backup,backup_inventory,verify,restore,BackupError
class EngineTests(unittest.TestCase):
 def test_backup_versions_verify_restore(self):
  with tempfile.TemporaryDirectory() as d:
   r=Path(d);s=r/"src";s.mkdir();(s/"a.txt").write_text("one");store=r/"store";self.assertEqual(backup([("data",s)],store,"j"),"V000001");(s/"a.txt").write_text("two");self.assertEqual(backup([("data",s)],store,"j"),"V000002");self.assertEqual(verify(store)["versions"],2);restore(store,"V000002",r/"out");self.assertEqual((r/"out/data/a.txt").read_text(),"two")
 def test_unchanged_is_idempotent(self):
  with tempfile.TemporaryDirectory() as d:
   r=Path(d);s=r/"src";s.mkdir();(s/"x").write_text("x");self.assertEqual(backup([("src",s)],r/"store","j"),backup([("src",s)],r/"store","j"))
 def test_restore_no_overwrite(self):
  with tempfile.TemporaryDirectory() as d:
   r=Path(d);s=r/"src";s.mkdir();(s/"x").write_text("x");store=r/"store";backup([("src",s)],store,"j");out=r/"out";out.mkdir()
   with self.assertRaises(BackupError):restore(store,"V000001",out)

 def test_rejects_destination_inside_source_before_creating_it(self):
  with tempfile.TemporaryDirectory() as d:
   source=Path(d)/"source";source.mkdir();(source/"document.txt").write_text("safe")
   destination=source/"Backups"
   with self.assertRaisesRegex(BackupError,"overlap"):
    backup([("data",source)],destination,"j")
   self.assertFalse(destination.exists())

 def test_rejects_source_inside_destination(self):
  with tempfile.TemporaryDirectory() as d:
   destination=Path(d)/"store";source=destination/"input";source.mkdir(parents=True)
   (source/"document.txt").write_text("safe")
   with self.assertRaisesRegex(BackupError,"overlap"):
    backup([("data",source)],destination,"j")

 def test_rejects_source_equal_to_destination(self):
  with tempfile.TemporaryDirectory() as d:
   same=Path(d)/"same";same.mkdir()
   with self.assertRaisesRegex(BackupError,"overlap"):
    backup([("data",same)],same,"j")

 def test_rejects_duplicate_source_aliases(self):
  with tempfile.TemporaryDirectory() as d:
   source=Path(d)/"source";source.mkdir();destination=Path(d)/"store"
   with self.assertRaisesRegex(BackupError,"duplicate source alias"):
    backup([("data",source),("data",source)],destination,"j")
   self.assertFalse(destination.exists())


class SharedRepositoryTests(unittest.TestCase):
 def test_identical_content_across_source_aliases_is_stored_once_and_restored_twice(self):
  import sqlite3
  with tempfile.TemporaryDirectory() as d:
   base=Path(d);downloads=base/"Downloads";documents=base/"Documents"
   downloads.mkdir();documents.mkdir()
   (downloads/"invoice.pdf").write_bytes(b"same invoice")
   (documents/"renamed-invoice.pdf").write_bytes(b"same invoice")
   store=base/"job-set";repository=base/"shared-repository"
   version=backup([("Downloads",downloads),("Documents",documents)],store,"multi",object_root=repository)
   self.assertEqual(version,"V000001")
   objects=list((repository/"Objects").rglob("*"))
   objects=[p for p in objects if p.is_file()]
   self.assertEqual(len(objects),1)
   db=sqlite3.connect(repository/"backup-index.sqlite3")
   try:
    self.assertEqual(db.execute("SELECT COUNT(*) FROM objects").fetchone()[0],1)
    self.assertEqual(db.execute("SELECT COUNT(*) FROM file_references").fetchone()[0],2)
   finally:
    db.close()
   output=base/"restored"
   restore(store,version,output)
   self.assertEqual((output/"Downloads/invoice.pdf").read_bytes(),b"same invoice")
   self.assertEqual((output/"Documents/renamed-invoice.pdf").read_bytes(),b"same invoice")
   self.assertEqual(verify(store)["unique_objects"],1)

 def test_shared_repository_reuses_content_between_backup_jobs(self):
  import sqlite3
  with tempfile.TemporaryDirectory() as d:
   base=Path(d);repo=base/"repo";src_a=base/"src-a";src_b=base/"src-b"
   src_a.mkdir();src_b.mkdir()
   (src_a/"a.bin").write_bytes(b"common payload")
   (src_b/"different-name.bin").write_bytes(b"common payload")
   backup([("source",src_a)],base/"job-a","job-a",object_root=repo)
   backup([("source",src_b)],base/"job-b","job-b",object_root=repo)
   physical=[p for p in (repo/"Objects").rglob("*") if p.is_file()]
   self.assertEqual(len(physical),1)
   db=sqlite3.connect(repo/"backup-index.sqlite3")
   try:
    self.assertEqual(db.execute("SELECT COUNT(*) FROM file_references").fetchone()[0],2)
   finally:
    db.close()
   restored=base/"restore-b"
   restore(base/"job-b","V000001",restored)
   self.assertEqual((restored/"source/different-name.bin").read_bytes(),b"common payload")

 def test_old_per_job_objects_migrate_to_shared_repository_without_rewriting_old_versions(self):
  with tempfile.TemporaryDirectory() as d:
   base=Path(d);source=base/"source";source.mkdir();(source/"a").write_bytes(b"legacy")
   dataset=base/"dataset";repository=base/"shared"
   old=backup([("data",source)],dataset,"job")
   self.assertEqual(old,"V000001")
   old_manifest=(dataset/"Versions/V000001/manifest.json").read_bytes()
   new=backup([("data",source)],dataset,"job",object_root=repository)
   self.assertEqual(new,"V000002")
   self.assertEqual((dataset/"Versions/V000001/manifest.json").read_bytes(),old_manifest)
   self.assertTrue((repository/"Objects").is_dir())
   self.assertEqual(verify(dataset)["versions"],2)
   out_old=base/"restore-old";out_new=base/"restore-new"
   restore(dataset,"V000001",out_old)
   restore(dataset,"V000002",out_new)
   self.assertEqual((out_old/"data/a").read_bytes(),b"legacy")
   self.assertEqual((out_new/"data/a").read_bytes(),b"legacy")

 def test_android_inventory_transfers_only_missing_unique_hashes(self):
  import hashlib
  with tempfile.TemporaryDirectory() as d:
   base=Path(d);dataset=base/"dataset";repository=base/"repo";stage=base/"staging";stage.mkdir()
   content=b"new object"
   sha=hashlib.sha256(content).hexdigest()
   inventory={
    "files": {
     "Camera/one.jpg":{"sha256":sha,"size":len(content),"mtime_ns":1_000_000_000,"mode":0o644},
     "Pictures/copy.jpg":{"sha256":sha,"size":len(content),"mtime_ns":2_000_000_000,"mode":0o644},
    },
    "directories":["Camera","Pictures"],
   }
   pulls=[]
   def fetch(logical, info, target):
    pulls.append(logical)
    target.write_bytes(content)
   result=backup_inventory(
    [("Camera","/storage/emulated/0/DCIM/Camera"),("Pictures","/storage/emulated/0/Pictures")],
    dataset,"android",inventory,fetch,object_root=repository,staging_parent=stage,
   )
   self.assertEqual(result,"V000001")
   self.assertEqual(len(pulls),1)
   self.assertEqual(verify(dataset)["unique_objects"],1)
   self.assertEqual(list(stage.iterdir()),[])
   restored=base/"restored"
   restore(dataset,result,restored)
   self.assertEqual((restored/"Camera/one.jpg").read_bytes(),content)
   self.assertEqual((restored/"Pictures/copy.jpg").read_bytes(),content)

 def test_latest_is_a_hardlink_view_not_an_extra_content_copy(self):
  with tempfile.TemporaryDirectory() as d:
   base=Path(d);source=base/"source";source.mkdir();(source/"a").write_bytes(b"linked")
   store=base/"store";repo=base/"repo"
   backup([("data",source)],store,"job",object_root=repo)
   latest=store/"Latest/data/a"
   obj=list((repo/"Objects").rglob("*"))
   obj=[p for p in obj if p.is_file()][0]
   self.assertEqual(latest.stat().st_ino,obj.stat().st_ino)
   self.assertEqual(latest.stat().st_dev,obj.stat().st_dev)


class IndexRecoveryTests(unittest.TestCase):
 def test_index_can_be_rebuilt_from_registered_manifests(self):
  import sqlite3
  from universal_backup.engine import rebuild_index
  with tempfile.TemporaryDirectory() as d:
   base=Path(d);repo=base/"repo";dataset=base/"dataset";src=base/"source"
   src.mkdir();(src/"one.txt").write_text("shared payload")
   backup([("source",src)],dataset,"recoverable",object_root=repo)
   index_path=repo/"backup-index.sqlite3"
   self.assertTrue(index_path.exists())
   index_path.unlink()
   result=rebuild_index(repo)
   self.assertEqual(result["backup_sets"],1)
   self.assertEqual(result["versions"],1)
   self.assertEqual(result["file_references"],1)
   db=sqlite3.connect(index_path)
   try:
    self.assertEqual(db.execute("SELECT COUNT(*) FROM file_references").fetchone()[0],1)
    self.assertEqual(db.execute("SELECT COUNT(*) FROM objects").fetchone()[0],1)
   finally:
    db.close()
   self.assertEqual(verify(dataset)["versions"],1)

class AdditionalRepositorySafetyTests(unittest.TestCase):
 def test_change_in_source_mapping_creates_new_manifest_even_with_same_content(self):
  with tempfile.TemporaryDirectory() as d:
   base=Path(d);first=base/"first";second=base/"second"
   first.mkdir();second.mkdir();(first/"same.txt").write_bytes(b"same");(second/"same.txt").write_bytes(b"same")
   dataset=base/"dataset";repo=base/"repo"
   self.assertEqual(backup([("docs",first)],dataset,"job",object_root=repo),"V000001")
   self.assertEqual(backup([("docs",second)],dataset,"job",object_root=repo),"V000002")
   self.assertEqual(verify(dataset)["versions"],2)

 def test_failed_index_rebuild_leaves_live_index_usable(self):
  import json
  import sqlite3
  from universal_backup.engine import rebuild_index
  with tempfile.TemporaryDirectory() as d:
   base=Path(d);repo=base/"repo";dataset=base/"dataset";src=base/"source"
   src.mkdir();(src/"file.txt").write_text("payload")
   backup([("src",src)],dataset,"job",object_root=repo)
   database=repo/"backup-index.sqlite3"
   (dataset/"Versions/V000001/manifest.json").write_text("{broken")
   with self.assertRaisesRegex(BackupError,"invalid manifest"):
    rebuild_index(repo)
   db=sqlite3.connect(database)
   try:
    self.assertEqual(db.execute("SELECT COUNT(*) FROM file_references").fetchone()[0],1)
    self.assertEqual(db.execute("SELECT COUNT(*) FROM objects").fetchone()[0],1)
   finally:
    db.close()

class LatestAndObjectRecoveryTests(unittest.TestCase):
 def test_missing_latest_view_is_rebuilt_without_new_version(self):
  with tempfile.TemporaryDirectory() as d:
   base=Path(d);source=base/"source";source.mkdir();(source/"a.txt").write_text("stable")
   dataset=base/"dataset";repo=base/"repo"
   self.assertEqual(backup([("source",source)],dataset,"job",object_root=repo),"V000001")
   import shutil
   shutil.rmtree(dataset/"Latest")
   self.assertEqual(backup([("source",source)],dataset,"job",object_root=repo),"V000001")
   self.assertEqual((dataset/"Latest/source/a.txt").read_text(),"stable")
   self.assertEqual(verify(dataset)["versions"],1)

 def test_missing_content_object_is_retransferred_in_new_version(self):
  with tempfile.TemporaryDirectory() as d:
   base=Path(d);source=base/"source";source.mkdir();(source/"a.txt").write_text("recover me")
   dataset=base/"dataset";repo=base/"repo"
   self.assertEqual(backup([("source",source)],dataset,"job",object_root=repo),"V000001")
   import json
   manifest=json.loads((dataset/"Versions/V000001/manifest.json").read_text())
   sha=manifest["files"]["source/a.txt"]["sha256"]
   from universal_backup.engine import _object_path
   _object_path(repo,sha).unlink()
   self.assertEqual(backup([("source",source)],dataset,"job",object_root=repo),"V000002")
   self.assertEqual(verify(dataset)["versions"],2)
   self.assertEqual((repo/"Objects"/sha[:2]/sha[2:]).read_text(),"recover me")

 def test_latest_symlink_is_rejected(self):
  with tempfile.TemporaryDirectory() as d:
   base=Path(d);source=base/"source";source.mkdir();(source/"a.txt").write_text("safe")
   dataset=base/"dataset";repo=base/"repo"
   from universal_backup.engine import backup, BackupError
   dataset.mkdir()
   (dataset/"Latest").symlink_to(base, target_is_directory=True)
   with self.assertRaisesRegex(BackupError,"Latest must not be a symbolic link"):
    backup([("source",source)],dataset,"job",object_root=repo)

import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
import jinja2

ROOT = Path(__file__).resolve().parents[3]
SHIM = '''#!/usr/bin/env python3
import base64, hashlib, json, os, pathlib, shutil, sys
root=pathlib.Path(os.environ['FAKE_ROOT'])
a=sys.argv[1:]
with (root/'calls').open('a') as f: f.write(pathlib.Path(sys.argv[0]).name+' '+ ' '.join(a)+'\\n')
if pathlib.Path(sys.argv[0]).name=='docker':
 if a[0]=='inspect': print('true')
 elif a[0]=='exec' and 'pg_dump' in a: print('fixture dump')
 sys.exit(0)
def val(k): return a[a.index(k)+1]
if a[:2]==['s3','cp']:
 if os.environ.get('FAIL_COPY'): sys.exit(4)
 urls=[x for x in a if x.startswith('s3://')]
 src=root/'s3'/urls[0][5:]; dst=root/'s3'/urls[1][5:]
 shutil.copytree(src,dst,dirs_exist_ok=True)
elif a[:2]==['s3api','list-objects-v2']:
 bucket=val('--bucket'); prefix=val('--prefix') if '--prefix' in a else ''
 folder=root/'s3'/bucket
 objects=[{'Key':str(p.relative_to(folder)),'Size':p.stat().st_size} for p in folder.rglob('*') if p.is_file() and str(p.relative_to(folder)).startswith(prefix)] if folder.exists() else []
 if bucket=='backup' and os.environ.get('BAD_SNAPSHOT'):
  for item in objects: item['Size']+=1
 print(json.dumps(objects or None))
elif a[:2]==['s3api','put-object']:
 dst=root/'s3'/val('--bucket')/val('--key'); dst.parent.mkdir(parents=True,exist_ok=True); shutil.copyfile(val('--body'),dst)
elif a[:2]==['s3api','head-object']:
 p=root/'s3'/val('--bucket')/val('--key'); print(p.stat().st_size,base64.b64encode(hashlib.sha256(p.read_bytes()).digest()).decode())
else: raise SystemExit('unsupported aws '+str(a))
'''
class BackupTests(unittest.TestCase):
 def run_backup(self, store='object_storage', fail=False, bad=False):
  temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);root=Path(temp.name)
  (root/'bin').mkdir()
  for name in ['aws','docker']:
   p=root/'bin'/name;p.write_text(SHIM);p.chmod(0o755)
  (root/'media/sled-repo').mkdir(parents=True);(root/'media/sled-repo/index').write_text('index')
  (root/'media/files').mkdir();(root/'media/files/image').write_bytes(b'legacy')
  if store=='object_storage': (root/'media/s3-bucket').write_text('media\n')
  (root/'s3/media/a').mkdir(parents=True);(root/'s3/media/a/avatar.webp').write_bytes(b'image bytes')
  script=root/'backup.sh';script.write_text(jinja2.Environment().from_string((ROOT/'ansible/roles/pomi_backup/templates/pomi-postgres-backup.j2').read_text()).render())
  env=dict(os.environ,PATH=str(root/'bin')+':'+os.environ['PATH'],FAKE_ROOT=str(root),AWS_DEFAULT_REGION='sa-east-1',POMI_BACKUP_BUCKET='backup',POMI_BACKUP_PREFIX='postgres/daily',POMI_POSTGRES_CONTAINER='db',POMI_POSTGRES_DATABASE='pomi',POMI_POSTGRES_USER='pomi',POMI_BACKUP_DIRECTORY=str(root/'backups'),POMI_MEDIA_ENABLED='true',POMI_APP_CONTAINER='app',POMI_PICTRS_CONTAINER='pictrs',POMI_PICTRS_DIRECTORY=str(root/'media'),POMI_MEDIA_BUCKET='media')
  if fail:env['FAIL_COPY']='1'
  if bad:env['BAD_SNAPSHOT']='1'
  result=subprocess.run(['bash',str(script)],env=env,capture_output=True,text=True)
  return root,result
 def test_s3_snapshot(self):
  root,result=self.run_backup();self.assertEqual(result.returncode,0,result.stderr)
  manifest=next((root/'s3/backup').rglob('manifest.json'));m=json.loads(manifest.read_text());self.assertEqual(m['version'],2)
  self.assertEqual((manifest.parent/'media/a/avatar.webp').read_bytes(),b'image bytes')
  with tarfile.open(manifest.parent/'pict-rs.tar.gz') as archive:self.assertTrue(all(n.startswith('sled-repo') for n in archive.getnames()))
 def test_legacy_snapshot(self):
  root,result=self.run_backup('filesystem');self.assertEqual(result.returncode,0,result.stderr)
  manifest=next((root/'s3/backup').rglob('manifest.json'));self.assertEqual(json.loads(manifest.read_text())['version'],1)
  with tarfile.open(manifest.parent/'pict-rs.tar.gz') as archive:self.assertIn('files/image',archive.getnames())
 def test_copy_failure_resumes_without_manifest(self):
  root,result=self.run_backup(fail=True);self.assertNotEqual(result.returncode,0)
  self.assertEqual(list((root/'s3/backup').rglob('manifest.json')),[])
  calls=(root/'calls').read_text();self.assertIn('docker start pictrs',calls);self.assertIn('docker start app',calls)
 def test_inventory_mismatch_rejected(self):
  root,result=self.run_backup(bad=True);self.assertNotEqual(result.returncode,0);self.assertIn('Snapshot S3 divergente',result.stderr)
  self.assertEqual(list((root/'s3/backup').rglob('manifest.json')),[])
unittest.main()

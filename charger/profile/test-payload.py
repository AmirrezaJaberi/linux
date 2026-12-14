import io,json,subprocess,sys,tarfile,tempfile,unittest
from pathlib import Path
class PayloadTests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
  self.base=Path(self.temp.name);self.stage=self.base/'stage';self.stage.mkdir()
  self.root=self.base/'root';self.root.mkdir();self.fw=self.base/'boot';self.fw.mkdir()
  self.release='6.18.68-v8-charger-fast1+'
  (self.stage/'kernel.json').write_text(json.dumps({'format':'charger-kernel-v1','release':self.release}))
 def run_payload(self,extra=None):
  with tarfile.open(self.stage/'payload.tar.gz','w:gz') as archive:
   names={f'lib/modules/{self.release}/modules.builtin':b'kernel/drivers/gpu/drm/vc4/vc4.ko\n','boot/bcm2710-rpi-3-b-plus.dtb':b'dtb'}
   if extra:names.update(extra)
   for name,data in names.items():
    info=tarfile.TarInfo(name);info.size=len(data);archive.addfile(info,io.BytesIO(data))
  return subprocess.run([sys.executable,str(Path(__file__).with_name('install_payload.py')),str(self.stage),str(self.root),str(self.fw)],capture_output=True,text=True)
 def test_isolated_module_and_dtb_install(self):
  result=self.run_payload();self.assertEqual(result.returncode,0,result.stderr)
  self.assertTrue((self.root/'usr/lib/modules'/self.release/'modules.builtin').exists())
  self.assertTrue((self.fw/'charger-fastboot/bcm2710-rpi-3-b-plus.dtb').exists())
 def test_traversal_is_rejected_before_writes(self):
  result=self.run_payload({'boot/../../outside':b'bad'})
  self.assertNotEqual(result.returncode,0)
  self.assertEqual(list(self.root.iterdir()),[])
 def test_module_symlink_escape_is_rejected(self):
  module=self.root/'usr/lib/modules';module.mkdir(parents=True)
  (module/self.release).symlink_to(self.base/'outside',target_is_directory=True)
  # A release-root symlink is rejected by the installer's root layout/checks;
  # file-level escapes must also be rejected within an otherwise valid root.
  (module/self.release).unlink();(module/self.release).mkdir()
  (module/self.release/'kernel').symlink_to(self.base/'outside',target_is_directory=True)
  result=self.run_payload({f'lib/modules/{self.release}/kernel/driver.ko':b'bad'})
  self.assertNotEqual(result.returncode,0)
  self.assertFalse((module/self.release/'modules.builtin').exists())
if __name__=='__main__':unittest.main()
